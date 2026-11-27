"""Vendor-neutral task orchestration and fallback policy."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import inspect
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional

from virtuoso.agents.capabilities import (
    AgentTaskCapability,
    parse_agent_capabilities,
    requires_workspace_mutation,
)
from virtuoso.agents.registry import AgentRegistry
from virtuoso.skill_bundle import SKILL_POLICY_VIOLATION
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore

from .events import (
    EventDispatchError,
    EventDispatcher,
    TASK_COMPLETED,
    TASK_CANCELLED,
    TASK_FAILED,
    TASK_STARTED,
)
from .models import (
    BOX_EVIDENCE_MODES,
    CompletionEvidence,
    Event,
    ExecutionResult,
    TaskStatus,
    WorkspaceAccessPolicy,
    normalize_box_evidence,
)
from .outbox import EventOutboxReconciler


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class OrchestrationOutcome:
    success: bool
    requested_agent: str
    completed_by: Optional[str]
    result: ExecutionResult
    attempts: List[ExecutionResult] = field(default_factory=list)


class Orchestrator:
    def __init__(
        self,
        registry: AgentRegistry,
        event_dispatcher: Optional[EventDispatcher] = None,
        run_tracker: Optional[Any] = None,
    ) -> None:
        self.registry = registry
        self.events = event_dispatcher or EventDispatcher()
        self.run_tracker = run_tracker

    def execute_task(
        self,
        task_store: TaskStore,
        task_id: str,
        agent_key: str,
        *,
        execution_path: Optional[Path] = None,
        required_capabilities: Iterable[str | AgentTaskCapability] = (),
        execution_context_factory: Optional[Callable[[int, str, str], Any]] = None,
        completion_evidence_factory: Optional[
            Callable[[ExecutionResult], CompletionEvidence]
        ] = None,
    ) -> OrchestrationOutcome:
        record = task_store.get_task(task_id)
        return self._execute(
            project=task_store.project,
            task_path=record.task_path,
            task_id=task_id,
            requested_agent=agent_key,
            task_store=task_store,
            execution_path=execution_path,
            required_capabilities=parse_agent_capabilities(
                required_capabilities,
                field_name="required_capabilities",
                allow_empty=True,
            ),
            execution_context_factory=execution_context_factory,
            completion_evidence_factory=completion_evidence_factory,
        )

    def execute_path(
        self, project: ProjectStore, task_path: Path, agent_key: str
    ) -> OrchestrationOutcome:
        return self._execute(
            project=project,
            task_path=Path(task_path),
            task_id=Path(task_path).stem,
            requested_agent=agent_key,
            task_store=None,
            execution_path=None,
            required_capabilities=(),
            execution_context_factory=None,
            completion_evidence_factory=None,
        )

    def _execute(
        self,
        *,
        project: ProjectStore,
        task_path: Path,
        task_id: str,
        requested_agent: str,
        task_store: Optional[TaskStore],
        execution_path: Optional[Path],
        required_capabilities: Iterable[AgentTaskCapability],
        execution_context_factory: Optional[Callable[[int, str, str], Any]],
        completion_evidence_factory: Optional[
            Callable[[ExecutionResult], CompletionEvidence]
        ],
    ) -> OrchestrationOutcome:
        pending = [requested_agent]
        visited = set()
        attempts: List[ExecutionResult] = []

        while pending:
            agent_key = pending.pop(0)
            if agent_key in visited:
                continue
            visited.add(agent_key)
            attempt_number = len(attempts) + 1
            tracked = None
            if task_store:
                if self.run_tracker is not None:
                    tracked = self.run_tracker.begin_attempt(
                        task_store, task_id, agent_key
                    )
                    attempt_number = tracked.attempt
                else:
                    state = task_store.begin_attempt(task_id, agent_key).state
                    attempt_number = state.attempt
            self.events.emit(
                Event(
                    TASK_STARTED,
                    _utc_now(),
                    project.project_name,
                    task_id=task_id,
                    agent=agent_key,
                    payload={
                        "attempt": attempt_number,
                        "run_id": tracked.run_id if tracked else None,
                        "box_mode": self._configured_box_mode(),
                    },
                )
            )
            execution_context = None
            if execution_context_factory is not None:
                try:
                    execution_context = execution_context_factory(
                        attempt_number,
                        tracked.run_id if tracked else f"attempt_{attempt_number}",
                        agent_key,
                    )
                except (OSError, RuntimeError, ValueError) as error:
                    result = ExecutionResult(
                        success=False,
                        agent=agent_key,
                        exit_code=None,
                        stderr=str(error),
                        error_type=(
                            str(error)
                            if str(error).startswith("artifact_")
                            or str(error).startswith("execution_context_")
                            else "execution_context_failed"
                        ),
                        started_at=_utc_now(),
                        finished_at=_utc_now(),
                    )
                    attempts.append(result)
                    if task_store:
                        task_store.record_attempt(
                            task_id,
                            attempt_number,
                            {"attempt": attempt_number, **result.to_dict()},
                        )
                    return self._finish_failure(
                        project,
                        task_id,
                        requested_agent,
                        result,
                        attempts,
                        task_store,
                        tracked,
                    )
            try:
                definition = self.registry.get_definition(agent_key)
                adapter = self.registry.get(agent_key)
            except (KeyError, ValueError) as error:
                result = ExecutionResult(
                    success=False,
                    agent=agent_key,
                    exit_code=None,
                    stderr=str(error),
                    error_type="invalid_agent",
                    started_at=_utc_now(),
                    finished_at=_utc_now(),
                )
                attempts.append(result)
                if task_store:
                    task_store.record_attempt(
                        task_id,
                        attempt_number,
                        {"attempt": attempt_number, **result.to_dict()},
                    )
                return self._finish_failure(
                    project,
                    task_id,
                    requested_agent,
                    result,
                    attempts,
                    task_store,
                    tracked,
                )
            execution_options = {
                "control": tracked.control if tracked else None,
            }
            if execution_path is not None:
                execution_options["execution_path"] = execution_path
            if (
                execution_context is not None
                and self._accepts_execution_context(adapter)
            ):
                execution_options["execution_context"] = execution_context
            workspace_access = WorkspaceAccessPolicy.for_workspace(
                execution_path or project.project_path,
                mutation_required=requires_workspace_mutation(required_capabilities),
            )
            if self._accepts_workspace_access(adapter):
                execution_options["workspace_access"] = workspace_access
            if self._accepts_option(adapter, "task_capabilities"):
                execution_options["task_capabilities"] = tuple(
                    str(getattr(item, "value", item)) for item in required_capabilities
                )
            result = adapter.execute(
                task_path, project.project_path, **execution_options
            )
            if result.process_success is None:
                result.process_success = bool(result.success and result.exit_code == 0)
            attempts.append(result)

            if task_store and (
                result.error_type == "cancelled"
                or task_store.get_task(task_id).state.status
                == TaskStatus.CANCEL_REQUESTED
            ):
                task_store.record_attempt(
                    task_id,
                    attempt_number,
                    {"attempt": attempt_number, **result.to_dict()},
                )
                return self._finish_cancelled(
                    project,
                    task_id,
                    requested_agent,
                    result,
                    attempts,
                    task_store,
                    tracked,
                )

            if result.success and completion_evidence_factory is not None:
                try:
                    evidence = completion_evidence_factory(result)
                    result.completion_evidence = evidence
                    if not evidence.allows_completion:
                        result.success = False
                        result.error_type = "no_required_changes"
                        result.stderr = evidence.reason or "Required workspace changes were not produced"
                except (OSError, ValueError) as error:
                    result.success = False
                    result.error_type = "completion_evidence_failed"
                    result.stderr = str(error) or error.__class__.__name__

            if task_store:
                task_store.record_attempt(
                    task_id,
                    attempt_number,
                    {"attempt": attempt_number, **result.to_dict()},
                )

            if result.success:
                completed_event = Event(
                    TASK_COMPLETED,
                    _utc_now(),
                    project.project_name,
                    task_id=task_id,
                    agent=agent_key,
                    payload={
                        "attempt": attempt_number,
                        "exit_code": result.exit_code,
                        "run_id": tracked.run_id if tracked else None,
                        "process_success": result.process_success,
                        "completion_evidence": (
                            result.completion_evidence.to_dict()
                            if result.completion_evidence else None
                        ),
                        "box_evidence": normalize_box_evidence(result.box_evidence),
                    },
                )
                if task_store and tracked and self.run_tracker is not None:
                    try:
                        resolved = self.run_tracker.finish_attempt(
                            task_store,
                            task_id,
                            tracked,
                            result,
                            task_status=TaskStatus.SUCCEEDED,
                            terminal_event_id=completed_event.event_id,
                        )
                    except EventDispatchError as error:
                        result = ExecutionResult(
                            success=False,
                            agent=agent_key,
                            exit_code=result.exit_code,
                            stdout=result.stdout,
                            stderr=str(error),
                            error_type="event_handler_failed",
                            started_at=result.started_at,
                            finished_at=_utc_now(),
                            duration_seconds=result.duration_seconds,
                            provider_reported_usage=result.provider_reported_usage,
                            usage_source=result.usage_source,
                            process_success=result.process_success,
                            completion_evidence=result.completion_evidence,
                            box_evidence=result.box_evidence,
                        )
                        attempts[-1] = result
                        return self._finish_failure(
                            project,
                            task_id,
                            requested_agent,
                            result,
                            attempts,
                            task_store,
                            tracked,
                        )
                    if resolved == TaskStatus.CANCELLED:
                        cancelled = ExecutionResult(
                            success=False,
                            agent=result.agent,
                            exit_code=result.exit_code,
                            stdout=result.stdout,
                            stderr=result.stderr,
                            error_type="cancelled",
                            started_at=result.started_at,
                            finished_at=result.finished_at or _utc_now(),
                            duration_seconds=result.duration_seconds,
                            provider_reported_usage=result.provider_reported_usage,
                            usage_source=result.usage_source,
                            process_success=result.process_success,
                            completion_evidence=result.completion_evidence,
                            box_evidence=result.box_evidence,
                        )
                        attempts[-1] = cancelled
                        return self._cancelled_outcome(
                            project,
                            task_id,
                            requested_agent,
                            cancelled,
                            attempts,
                            task_store=task_store,
                            tracked=tracked,
                        )
                elif task_store:
                    try:
                        self.events.emit_critical(completed_event)
                    except EventDispatchError as error:
                        result = self._event_handler_failure(result, error)
                        attempts[-1] = result
                        return self._finish_failure(
                            project,
                            task_id,
                            requested_agent,
                            result,
                            attempts,
                            task_store,
                            tracked,
                        )
                    task_store.mark_succeeded(task_id, result=result.stdout[-4000:])
                else:
                    try:
                        self.events.emit_critical(completed_event)
                    except EventDispatchError as error:
                        result = self._event_handler_failure(result, error)
                        attempts[-1] = result
                        return self._finish_failure(
                            project,
                            task_id,
                            requested_agent,
                            result,
                            attempts,
                            task_store,
                            tracked,
                        )
                self._publish_terminal(
                    completed_event,
                    task_store=task_store,
                    tracked=tracked,
                    critical_already_emitted=True,
                )
                return OrchestrationOutcome(
                    True, requested_agent, agent_key, result, attempts
                )

            # A skill policy violation is never retried elsewhere, whatever
            # fallback_on lists: the run broke policy, it did not fail over.
            if (
                result.error_type in definition.fallback_on
                and result.error_type != SKILL_POLICY_VIOLATION
            ):
                for fallback_key in definition.fallback:
                    try:
                        if not self.registry.supports(
                            fallback_key, required_capabilities
                        ):
                            continue
                        availability = self.registry.detect(fallback_key)
                    except (KeyError, ValueError):
                        continue
                    if availability.available and availability.supported:
                        pending.append(fallback_key)
            if pending and task_store and tracked and self.run_tracker is not None:
                self.run_tracker.finish_attempt(
                    task_store,
                    task_id,
                    tracked,
                    result,
                    task_status=None,
                )
            if not pending:
                return self._finish_failure(
                    project,
                    task_id,
                    requested_agent,
                    result,
                    attempts,
                    task_store,
                    tracked,
                )

        impossible = ExecutionResult(
            False,
            requested_agent,
            None,
            stderr="No agent attempts were available",
            error_type="invalid_agent",
        )
        return self._finish_failure(
            project, task_id, requested_agent, impossible, attempts, task_store
        )

    def _finish_failure(
        self,
        project: ProjectStore,
        task_id: str,
        requested_agent: str,
        result: ExecutionResult,
        attempts: List[ExecutionResult],
        task_store: Optional[TaskStore],
        tracked=None,
    ) -> OrchestrationOutcome:
        if task_store and tracked and self.run_tracker is not None:
            self.run_tracker.finish_attempt(
                task_store,
                task_id,
                tracked,
                result,
                task_status=TaskStatus.FAILED,
            )
        elif task_store:
            task_store.mark_failed(
                task_id, result.stderr or result.error_type or "Agent execution failed"
            )
        self._publish_terminal(
            Event(
                TASK_FAILED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=result.agent,
                payload={
                    "attempt": len(attempts),
                    "error_type": result.error_type,
                    "exit_code": result.exit_code,
                    "run_id": tracked.run_id if tracked else None,
                    "process_success": result.process_success,
                    "completion_evidence": (
                        result.completion_evidence.to_dict()
                        if result.completion_evidence else None
                    ),
                    "box_evidence": normalize_box_evidence(result.box_evidence),
                },
            ),
            task_store=task_store,
            tracked=tracked,
        )
        return OrchestrationOutcome(
            False, requested_agent, None, result, attempts
        )

    def _finish_cancelled(
        self,
        project: ProjectStore,
        task_id: str,
        requested_agent: str,
        result: ExecutionResult,
        attempts: List[ExecutionResult],
        task_store: TaskStore,
        tracked,
    ) -> OrchestrationOutcome:
        cancelled = ExecutionResult(
            success=False,
            agent=result.agent,
            exit_code=result.exit_code,
            stdout=result.stdout,
            stderr=result.stderr,
            error_type="cancelled",
            started_at=result.started_at,
            finished_at=result.finished_at or _utc_now(),
            duration_seconds=result.duration_seconds,
            provider_reported_usage=result.provider_reported_usage,
            usage_source=result.usage_source,
            process_success=result.process_success,
            completion_evidence=result.completion_evidence,
            box_evidence=result.box_evidence,
        )
        attempts[-1] = cancelled
        if tracked and self.run_tracker is not None:
            self.run_tracker.finish_attempt(
                task_store,
                task_id,
                tracked,
                cancelled,
                task_status=TaskStatus.CANCELLED,
            )
        else:
            task_store.update_state(task_id, TaskStatus.CANCELLED, error="cancelled")
        return self._cancelled_outcome(
            project,
            task_id,
            requested_agent,
            cancelled,
            attempts,
            task_store=task_store,
            tracked=tracked,
        )

    def _cancelled_outcome(
        self,
        project: ProjectStore,
        task_id: str,
        requested_agent: str,
        result: ExecutionResult,
        attempts: List[ExecutionResult],
        *,
        task_store: Optional[TaskStore] = None,
        tracked=None,
    ) -> OrchestrationOutcome:
        self._publish_terminal(
            Event(
                TASK_CANCELLED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=result.agent,
                payload={
                    "attempt": len(attempts),
                    "run_id": tracked.run_id if tracked else None,
                    "box_evidence": normalize_box_evidence(result.box_evidence),
                },
            ),
            task_store=task_store,
            tracked=tracked,
        )
        return OrchestrationOutcome(False, requested_agent, None, result, attempts)

    def _publish_terminal(
        self,
        event: Event,
        *,
        task_store: Optional[TaskStore],
        tracked,
        critical_already_emitted: bool = False,
    ) -> None:
        if task_store is not None and tracked is not None and event.task_id is not None:
            terminal = task_store.ensure_terminal_outbox(
                event.task_id, tracked.run_id
            )
            if terminal is not None:
                EventOutboxReconciler(
                    task_store, self.events, retry_seconds=0
                ).deliver(terminal.event_id)
            return
        if not critical_already_emitted:
            try:
                self.events.emit_critical(event)
            except EventDispatchError:
                # The durable outcome is already authoritative. A terminal hook
                # cannot rewrite it; noncritical audit/visibility must still run.
                pass
        self.events.emit_noncritical(event)

    @staticmethod
    def _accepts_execution_context(adapter: Any) -> bool:
        parameters = inspect.signature(adapter.execute).parameters.values()
        return any(
            item.name == "execution_context"
            or item.kind == inspect.Parameter.VAR_KEYWORD
            for item in parameters
        )

    @staticmethod
    def _accepts_option(adapter: Any, name: str) -> bool:
        """Only a named parameter: a fake adapter taking ``**kwargs`` keeps
        receiving exactly the options it did before."""
        parameters = inspect.signature(adapter.execute).parameters.values()
        return any(item.name == name for item in parameters)

    @staticmethod
    def _accepts_workspace_access(adapter: Any) -> bool:
        parameters = inspect.signature(adapter.execute).parameters.values()
        return any(
            item.name == "workspace_access"
            or item.kind == inspect.Parameter.VAR_KEYWORD
            for item in parameters
        )

    @staticmethod
    def _event_handler_failure(
        result: ExecutionResult, error: EventDispatchError
    ) -> ExecutionResult:
        return ExecutionResult(
            success=False,
            agent=result.agent,
            exit_code=result.exit_code,
            stdout=result.stdout,
            stderr=str(error),
            error_type="event_handler_failed",
            started_at=result.started_at,
            finished_at=_utc_now(),
            duration_seconds=result.duration_seconds,
            provider_reported_usage=result.provider_reported_usage,
            usage_source=result.usage_source,
            process_success=result.process_success,
            completion_evidence=result.completion_evidence,
            workspace_access=result.workspace_access,
            box_evidence=result.box_evidence,
        )

    def _configured_box_mode(self) -> Optional[str]:
        policy = getattr(self.registry, "box_policy", None)
        mode = getattr(policy, "mode", None)
        return mode if mode in BOX_EVIDENCE_MODES else None
