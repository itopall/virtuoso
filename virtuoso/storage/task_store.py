"""Durable task documents and validated state transitions."""

import json
import logging
import os
import re
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

from virtuoso.core.models import (
    ExecutionResult,
    RunState,
    RunStatus,
    TaskState,
    TaskStatus,
    normalize_box_evidence,
)
from virtuoso.agents.capabilities import parse_agent_capabilities
from virtuoso.core.analyzer import (
    RequirementSuggestionDecision,
    SuggestionStatus,
    task_source_fingerprint,
)

from .filesystem import (
    atomic_create_json,
    atomic_write_json,
    atomic_write_text,
    sync_directory,
)
from .project_store import ProjectBoundaryError, ProjectStore
from .locking import LockManager
from .outbox import OutboxIssue, OutboxRecord, OutboxStore


TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
RUN_ID_PATTERN = re.compile(r"^run_[a-f0-9]{32}$")
LOGGER = logging.getLogger(__name__)
TERMINAL_STATUSES = {
    TaskStatus.SUCCEEDED,
    TaskStatus.FAILED,
    TaskStatus.BLOCKED,
    TaskStatus.CANCELLED,
}
ALLOWED_TRANSITIONS = {
    TaskStatus.QUEUED: {
        TaskStatus.RUNNING,
        TaskStatus.BLOCKED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.RUNNING: {
        TaskStatus.SUCCEEDED,
        TaskStatus.FAILED,
        TaskStatus.BLOCKED,
        TaskStatus.CANCEL_REQUESTED,
        TaskStatus.RETRY_WAIT,
    },
    TaskStatus.CANCEL_REQUESTED: {
        TaskStatus.CANCELLED,
        TaskStatus.SUCCEEDED,
        TaskStatus.FAILED,
        TaskStatus.BLOCKED,
    },
    TaskStatus.SUCCEEDED: set(),
    TaskStatus.FAILED: {TaskStatus.RETRY_WAIT, TaskStatus.QUEUED},
    TaskStatus.BLOCKED: {TaskStatus.RETRY_WAIT, TaskStatus.QUEUED},
    TaskStatus.CANCELLED: {TaskStatus.QUEUED},
    TaskStatus.RETRY_WAIT: {
        TaskStatus.QUEUED,
        TaskStatus.BLOCKED,
        TaskStatus.CANCELLED,
    },
}


class TaskNotFoundError(FileNotFoundError):
    pass


class InvalidTaskTransition(ValueError):
    pass


class RetryLimitReached(InvalidTaskTransition):
    pass


@dataclass(frozen=True)
class TaskRecord:
    state: TaskState
    task_path: Path
    state_path: Path


@dataclass(frozen=True)
class RunRecord:
    state: RunState
    state_path: Path


@dataclass(frozen=True)
class StorageIssue:
    project: str
    path: Path
    record_type: str
    error: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TaskStore:
    def __init__(
        self,
        project: ProjectStore,
        *,
        lock_timeout_seconds: float = 5.0,
        stale_lock_seconds: float = 3600.0,
    ) -> None:
        self.project = project
        self.lock_timeout_seconds = lock_timeout_seconds
        self.stale_lock_seconds = stale_lock_seconds
        self.lock_manager = LockManager(project.ai_dir)

    def _validate_task_id(self, task_id: str) -> str:
        if not TASK_ID_PATTERN.fullmatch(task_id):
            raise ProjectBoundaryError(f"Invalid task id: {task_id!r}")
        return task_id

    @staticmethod
    def generate_task_id() -> str:
        return f"task_{uuid.uuid4().hex}"

    @staticmethod
    def generate_run_id() -> str:
        return f"run_{uuid.uuid4().hex}"

    def _task_directory(self, task_id: str) -> Path:
        valid_id = self._validate_task_id(task_id)
        path = (self.project.tasks_dir / valid_id).resolve()
        try:
            path.relative_to(self.project.tasks_dir.resolve())
        except ValueError as error:
            raise ProjectBoundaryError(f"Task path escapes project: {task_id!r}") from error
        return path

    def create_task(
        self,
        task_markdown: str,
        agent: Optional[str] = None,
        task_id: Optional[str] = None,
        max_retries: int = 0,
        *,
        routing_mode: str = "explicit",
        required_capabilities: Iterable[str] = (),
        preferred_capabilities: Iterable[str] = (),
        excluded_agents: Iterable[str] = (),
        initial_status: TaskStatus = TaskStatus.QUEUED,
        goal_id: Optional[str] = None,
        plan_id: Optional[str] = None,
        plan_version_id: Optional[str] = None,
        plan_version: Optional[int] = None,
        plan_node_id: Optional[str] = None,
        preferred_roles: Iterable[str] = (),
        task_category: str = "primary_task",
        parent_task_id: Optional[str] = None,
        delegation_id: Optional[str] = None,
        delegation_depth: int = 0,
        approved_delegation_spec_id: Optional[str] = None,
    ) -> TaskRecord:
        required = self._validated_capabilities(
            required_capabilities, "required_capabilities"
        )
        preferred = self._validated_capabilities(
            preferred_capabilities, "preferred_capabilities"
        )
        excluded = self._validated_agents(excluded_agents, "excluded_agents")
        from virtuoso.agents.roles import parse_agent_roles
        roles=tuple(item.value for item in parse_agent_roles(preferred_roles,field_name="preferred_roles"))
        if task_category not in {"primary_task","support_task"}: raise ValueError("Invalid task category")
        if delegation_depth<0: raise ValueError("Invalid delegation depth")
        if task_category=="support_task" and not all((parent_task_id,delegation_id,approved_delegation_spec_id)): raise ValueError("Support task linkage must be complete")
        if routing_mode not in {"explicit", "automatic"}:
            raise ValueError(f"Invalid routing mode: {routing_mode}")
        if routing_mode == "automatic" and agent != "auto":
            raise ValueError("Automatic routing requires agent=auto")
        if routing_mode == "explicit" and agent == "auto":
            raise ValueError("Explicit routing cannot use agent=auto")
        if initial_status not in {TaskStatus.QUEUED, TaskStatus.BLOCKED}:
            raise ValueError("Task initial status is invalid")
        plan_values = (goal_id, plan_id, plan_version_id, plan_version, plan_node_id)
        if any(item is not None for item in plan_values) and not all(item is not None for item in plan_values):
            raise ValueError("Plan task linkage must be complete")
        identifier = self._validate_task_id(task_id or self.generate_task_id())
        task_dir = self._task_directory(identifier)
        if task_dir.exists():
            raise FileExistsError(f"Task already exists: {identifier}")
        created_at = _utc_now()
        state = TaskState(
            id=identifier,
            project=self.project.project_name,
            status=initial_status,
            agent=agent,
            requested_agent=agent,
            selected_agent=None if routing_mode == "automatic" else agent,
            routing_mode=routing_mode,
            required_capabilities=list(required),
            preferred_capabilities=list(preferred),
            excluded_agents=list(excluded),
            attempt=0,
            created_at=created_at,
            updated_at=created_at,
            max_retries=max(0, max_retries),
            goal_id=goal_id,
            plan_id=plan_id,
            plan_version_id=plan_version_id,
            plan_version=plan_version,
            plan_node_id=plan_node_id,
            dependency_state=("waiting" if initial_status == TaskStatus.BLOCKED and goal_id else None),
            preferred_roles=list(roles),task_category=task_category,parent_task_id=parent_task_id,
            delegation_id=delegation_id,delegation_depth=delegation_depth,
            approved_delegation_spec_id=approved_delegation_spec_id,
        )
        temporary_dir = Path(
            tempfile.mkdtemp(prefix=".task.", dir=str(self.project.tasks_dir))
        )
        try:
            atomic_write_text(temporary_dir / "task.md", task_markdown)
            atomic_write_json(temporary_dir / "state.json", state.to_dict())
            try:
                os.rename(str(temporary_dir), str(task_dir))
                sync_directory(self.project.tasks_dir)
            except FileExistsError as error:
                raise FileExistsError(f"Task already exists: {identifier}") from error
        finally:
            if temporary_dir.exists():
                for temporary_file in (temporary_dir / "task.md", temporary_dir / "state.json"):
                    temporary_file.unlink(missing_ok=True)
                temporary_dir.rmdir()
        task_path = task_dir / "task.md"
        state_path = task_dir / "state.json"
        return TaskRecord(state, task_path, state_path)

    def get_task(self, task_id: str) -> TaskRecord:
        task_dir = self._task_directory(task_id)
        task_path = task_dir / "task.md"
        state_path = task_dir / "state.json"
        if not task_path.is_file() or not state_path.is_file():
            raise TaskNotFoundError(task_id)
        with state_path.open("r", encoding="utf-8") as handle:
            state = TaskState.from_dict(json.load(handle))
        self._validate_routing_state(state)
        return TaskRecord(state, task_path, state_path)

    def iter_tasks(self) -> Iterable[TaskRecord]:
        records, _ = self.scan_tasks()
        yield from records

    def scan_tasks(self) -> Tuple[List[TaskRecord], List[StorageIssue]]:
        records: List[TaskRecord] = []
        issues: List[StorageIssue] = []
        for task_dir in sorted(self.project.tasks_dir.iterdir()):
            if not task_dir.is_dir() or task_dir.name.startswith("."):
                continue
            state_path = task_dir / "state.json"
            task_path = task_dir / "task.md"
            if not state_path.exists() and not task_path.exists():
                continue
            try:
                record = self.get_task(task_dir.name)
            except (TaskNotFoundError, ValueError, json.JSONDecodeError) as error:
                issues.append(
                    StorageIssue(
                        self.project.project_name,
                        state_path if state_path.exists() else task_path,
                        "task_state",
                        str(error) or error.__class__.__name__,
                    )
                )
                continue
            records.append(record)
            _, run_issues = self.scan_runs(record.state.id)
            issues.extend(run_issues)
        return records, issues

    def iter_task_documents(self) -> Iterable[Path]:
        yield from sorted(self.project.tasks_dir.glob("task_*.md"))
        yield from sorted(self.project.tasks_dir.glob("*/task.md"))

    def record_attempt(self, task_id: str, attempt: int, payload) -> Path:
        record = self.get_task(task_id)
        attempts_dir = record.state_path.parent / "attempts"
        attempts_dir.mkdir(exist_ok=True)
        attempt_path = attempts_dir / f"attempt_{attempt:03d}.json"
        if not atomic_create_json(attempt_path, payload):
            raise FileExistsError(f"Attempt already recorded: {task_id}/{attempt}")
        return attempt_path

    def get_attempt(self, task_id: str, attempt: int) -> dict:
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            raise ValueError("Attempt must be a positive integer")
        record = self.get_task(task_id)
        path = record.state_path.parent / "attempts" / f"attempt_{attempt:03d}.json"
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict) or payload.get("attempt") != attempt:
            raise ValueError("Attempt record identity mismatch")
        return payload

    def scan_attempts(self, task_id: str) -> Tuple[List[dict], List[StorageIssue]]:
        record = self.get_task(task_id)
        root = record.state_path.parent / "attempts"
        values, issues = [], []
        if not root.is_dir():
            return values, issues
        for path in sorted(root.glob("attempt_*.json")):
            try:
                number = int(path.stem.split("_", 1)[1])
                values.append(self.get_attempt(task_id, number))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append(StorageIssue(self.project.project_name, path, "attempt_state", str(error)))
        return values, issues

    def begin_attempt(self, task_id: str, agent: str) -> TaskRecord:
        with self._task_lock(task_id, f"begin-attempt:{agent}"):
            record = self.get_task(task_id)
            state = record.state
            if state.status not in {TaskStatus.QUEUED, TaskStatus.RUNNING}:
                raise InvalidTaskTransition(
                    f"Cannot start attempt from status {state.status.value}"
                )
            now = _utc_now()
            state.status = TaskStatus.RUNNING
            state.agent = agent
            state.attempt += 1
            state.started_at = state.started_at or now
            state.updated_at = now
            state.completed_at = None
            state.error = None
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def claim_for_execution(self, task_id: str) -> TaskRecord:
        """Atomically reserve a queued task before routing and external mutation."""
        with self._task_lock(task_id, "execution-claim"):
            record = self.get_task(task_id)
            state = record.state
            if state.status != TaskStatus.QUEUED:
                raise InvalidTaskTransition(
                    f"Cannot claim workspace from {state.status.value}"
                )
            now = _utc_now()
            state.status = TaskStatus.RUNNING
            state.started_at = state.started_at or now
            state.updated_at = now
            state.completed_at = None
            state.active_run_id = None
            state.error = None
            state.requirement_resolution_id = None
            state.routing_decision_id = None
            state.selected_agent = None
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def release_dependency_task(self, task_id: str) -> TaskRecord:
        with self._task_lock(task_id, "dependency-ready"):
            record = self.get_task(task_id); state = record.state
            if state.status == TaskStatus.QUEUED and state.dependency_state == "ready":
                return record
            if state.status != TaskStatus.BLOCKED or state.dependency_state not in {"waiting", "blocked"}:
                raise InvalidTaskTransition("Task is not dependency-waiting")
            state.status = TaskStatus.QUEUED; state.dependency_state = "ready"
            state.error = None; state.last_error_message = None; state.updated_at = _utc_now()
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def mark_dependency_blocked(self, task_id: str, reason: str) -> TaskRecord:
        with self._task_lock(task_id, "dependency-blocked"):
            record=self.get_task(task_id); state=record.state
            if state.status in {TaskStatus.RUNNING, TaskStatus.SUCCEEDED}: return record
            state.status=TaskStatus.BLOCKED; state.dependency_state="blocked"
            state.error=reason[:1000]; state.last_error_message=reason[:1000]; state.updated_at=_utc_now()
            atomic_write_json(record.state_path,state.to_dict()); return TaskRecord(state,record.task_path,record.state_path)

    def claim_for_workspace(self, task_id: str, agent: Optional[str] = None) -> TaskRecord:
        """Backward-compatible wrapper around the route-before-workspace claim."""
        record = self.claim_for_execution(task_id)
        if agent is not None:
            return self.record_routing(
                task_id,
                routing_decision_id=None,
                selected_agent=agent,
                routing_mode=record.state.routing_mode,
            )
        return record

    def record_routing(
        self,
        task_id: str,
        *,
        routing_decision_id: Optional[str],
        selected_agent: str,
        routing_mode: str,
    ) -> TaskRecord:
        with self._task_lock(task_id, f"routing:{routing_decision_id or selected_agent}"):
            record = self.get_task(task_id)
            state = record.state
            if state.status != TaskStatus.RUNNING or state.active_run_id is not None:
                raise InvalidTaskTransition(
                    f"Cannot record routing from {state.status.value}"
                )
            state.agent = selected_agent
            state.selected_agent = selected_agent
            state.routing_mode = routing_mode
            state.routing_decision_id = routing_decision_id
            state.updated_at = _utc_now()
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def block_routing_failure(self, task_id: str, message: str) -> TaskRecord:
        return self.block_workspace_failure(task_id, message, "no_eligible_agent")

    def record_requirement_resolution(
        self, task_id: str, resolution_id: str
    ) -> TaskRecord:
        with self._task_lock(task_id, f"requirements:{resolution_id}"):
            record = self.get_task(task_id)
            state = record.state
            if state.status != TaskStatus.RUNNING or state.active_run_id is not None:
                raise InvalidTaskTransition(
                    f"Cannot record requirement resolution from {state.status.value}"
                )
            state.requirement_resolution_id = resolution_id
            state.updated_at = _utc_now()
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def amend_requirements(
        self,
        task_id: str,
        *,
        required_capabilities: Iterable[str] = (),
        preferred_capabilities: Iterable[str] = (),
        excluded_agents: Iterable[str] = (),
        task_description: Optional[str] = None,
    ) -> TaskRecord:
        required = self._validated_capabilities(
            required_capabilities, "required_capabilities"
        )
        preferred = self._validated_capabilities(
            preferred_capabilities, "preferred_capabilities"
        )
        excluded = self._validated_agents(excluded_agents, "excluded_agents")
        with self._task_lock(task_id, "requirements-amend"):
            record = self.get_task(task_id)
            state = record.state
            if state.status != TaskStatus.QUEUED or state.started_at is not None:
                raise InvalidTaskTransition(
                    "Task requirements can only be amended before the first claim"
                )
            state.required_capabilities = list(required)
            state.preferred_capabilities = list(preferred)
            state.excluded_agents = list(excluded)
            state.accepted_requirement_suggestion_id = None
            state.accepted_requirement_decision_id = None
            state.updated_at = _utc_now()
            if task_description is not None:
                description = task_description.strip()
                if not description:
                    raise ValueError("Task description must not be empty")
                markdown = record.task_path.read_text(encoding="utf-8")
                marker = "\n## Görev\n"
                if marker not in markdown:
                    raise ValueError("Task document has no editable description section")
                prefix, _ = markdown.split(marker, 1)
                atomic_write_text(record.task_path, f"{prefix}{marker}{description}\n")
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def source_fingerprint(self, task_id: str) -> str:
        record = self.get_task(task_id)
        return task_source_fingerprint(
            record.task_path.read_text(encoding="utf-8"), record.state
        )

    def commit_suggestion_decision(
        self,
        task_id: str,
        *,
        expected_fingerprint: str,
        decision: RequirementSuggestionDecision,
        suggestion_store,
    ) -> TaskRecord:
        """Persist a decision then link accepted metadata under the task lock.

        A crash after append but before the state link leaves a harmless orphan
        decision; only the task-state link makes accepted advisory data authoritative.
        """
        with self._task_lock(task_id, f"suggestion-decision:{decision.decision_id}"):
            record = self.get_task(task_id)
            state = record.state
            if state.status != TaskStatus.QUEUED or state.started_at is not None:
                raise InvalidTaskTransition(
                    "Requirement suggestions can only be decided before the first claim"
                )
            current = task_source_fingerprint(
                record.task_path.read_text(encoding="utf-8"), state
            )
            if current != expected_fingerprint:
                raise InvalidTaskTransition("Requirement suggestion is stale")
            suggestion_store.decide(decision)
            if decision.status in {SuggestionStatus.ACCEPTED, SuggestionStatus.MODIFIED}:
                state.required_capabilities = [
                    item.value for item in decision.required_capabilities
                ]
                state.preferred_capabilities = [
                    item.value for item in decision.preferred_capabilities
                ]
                state.accepted_requirement_suggestion_id = decision.suggestion_id
                state.accepted_requirement_decision_id = decision.decision_id
                state.updated_at = _utc_now()
                atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def reconcile_decision_links(
        self,
        task_id: str,
        *,
        resolution_id: Optional[str] = None,
        routing_decision_id: Optional[str] = None,
        selected_agent: Optional[str] = None,
        routing_mode: Optional[str] = None,
    ) -> TaskRecord:
        with self._task_lock(task_id, "decision-link-reconcile"):
            record = self.get_task(task_id)
            state = record.state
            if state.status != TaskStatus.RUNNING or state.active_run_id is not None:
                raise InvalidTaskTransition(
                    f"Cannot reconcile decision links from {state.status.value}"
                )
            if resolution_id and state.requirement_resolution_id is None:
                state.requirement_resolution_id = resolution_id
            if routing_decision_id and state.routing_decision_id is None:
                if not selected_agent or routing_mode not in {"explicit", "automatic"}:
                    raise ValueError("Routing reconciliation requires selected agent and mode")
                state.routing_decision_id = routing_decision_id
                state.selected_agent = selected_agent
                state.agent = selected_agent
                state.routing_mode = routing_mode
            state.updated_at = _utc_now()
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def block_workspace_failure(
        self, task_id: str, message: str, error_type: str
    ) -> TaskRecord:
        with self._task_lock(task_id, "workspace-failed"):
            record = self.get_task(task_id)
            state = record.state
            if state.status != TaskStatus.RUNNING or state.active_run_id is not None:
                raise InvalidTaskTransition(
                    f"Cannot block workspace failure from {state.status.value}"
                )
            now = _utc_now()
            state.status = TaskStatus.BLOCKED
            state.updated_at = now
            state.completed_at = now
            state.last_failure_type = error_type
            state.last_error_message = message[:1000]
            state.error = state.last_error_message
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def begin_run(
        self,
        task_id: str,
        agent: str,
        *,
        run_id: Optional[str] = None,
        owner_pid: Optional[int] = None,
        owner_supervisor_id: Optional[str] = None,
        owner_process_start_identity: Optional[str] = None,
        workspace_id: Optional[str] = None,
        workspace_path: Optional[str] = None,
        workspace_branch: Optional[str] = None,
        workspace_base_revision: Optional[str] = None,
    ) -> tuple[TaskRecord, RunRecord]:
        identifier = run_id or self.generate_run_id()
        if not RUN_ID_PATTERN.fullmatch(identifier):
            raise ProjectBoundaryError(f"Invalid run id: {identifier!r}")
        with self._task_lock(task_id, f"claim:{identifier}"):
            record = self.get_task(task_id)
            state = record.state
            if state.status not in {TaskStatus.QUEUED, TaskStatus.RUNNING}:
                raise InvalidTaskTransition(
                    f"Cannot claim run from status {state.status.value}"
                )
            now = _utc_now()
            attempt = state.attempt + 1
            run_state = RunState(
                run_id=identifier,
                task_id=task_id,
                attempt=attempt,
                agent=agent,
                status=RunStatus.STARTING,
                owner_pid=owner_pid if owner_pid is not None else os.getpid(),
                owner_supervisor_id=owner_supervisor_id,
                owner_process_start_identity=owner_process_start_identity,
                workspace_id=workspace_id,
                workspace_path=workspace_path,
                workspace_branch=workspace_branch,
                workspace_base_revision=workspace_base_revision,
                started_at=now,
                heartbeat_at=now,
            )
            run_path = self._run_path(task_id, identifier)
            if not atomic_create_json(run_path, run_state.to_dict()):
                raise FileExistsError(f"Run already exists: {task_id}/{identifier}")
            state.status = TaskStatus.RUNNING
            state.agent = agent
            state.attempt = attempt
            state.started_at = state.started_at or now
            state.updated_at = now
            state.completed_at = None
            state.active_run_id = identifier
            state.error = None
            atomic_write_json(record.state_path, state.to_dict())
            return (
                TaskRecord(state, record.task_path, record.state_path),
                RunRecord(run_state, run_path),
            )

    def get_run(self, task_id: str, run_id: str) -> RunRecord:
        path = self._run_path(task_id, run_id)
        if not path.is_file():
            raise TaskNotFoundError(f"{task_id}/{run_id}")
        with path.open("r", encoding="utf-8") as handle:
            state = RunState.from_dict(json.load(handle))
        if state.task_id != task_id or state.run_id != run_id:
            raise ValueError(f"Run identity mismatch: {task_id}/{run_id}")
        return RunRecord(state, path)

    def iter_runs(self, task_id: str) -> Iterable[RunRecord]:
        records, _ = self.scan_runs(task_id)
        yield from records

    def scan_runs(self, task_id: str) -> Tuple[List[RunRecord], List[StorageIssue]]:
        records: List[RunRecord] = []
        issues: List[StorageIssue] = []
        runs_dir = self._task_directory(task_id) / "runs"
        if not runs_dir.is_dir():
            return records, issues
        for path in sorted(runs_dir.glob("run_*.json")):
            try:
                records.append(self.get_run(task_id, path.stem))
            except (TaskNotFoundError, ValueError, json.JSONDecodeError) as error:
                issues.append(
                    StorageIssue(
                        self.project.project_name,
                        path,
                        "run_state",
                        str(error) or error.__class__.__name__,
                    )
                )
        return records, issues

    def update_run(self, task_id: str, run_id: str, **changes) -> RunRecord:
        with self._task_lock(task_id, f"update-run:{run_id}"):
            record = self.get_run(task_id, run_id)
            state = record.state
            for key, value in changes.items():
                if not hasattr(state, key):
                    raise ValueError(f"Unknown run field: {key}")
                if key == "status" and not isinstance(value, RunStatus):
                    value = RunStatus(value)
                setattr(state, key, value)
            atomic_write_json(record.state_path, state.to_dict())
            return RunRecord(state, record.state_path)

    def finish_run(
        self,
        task_id: str,
        run_id: str,
        execution: ExecutionResult,
        *,
        task_status: Optional[TaskStatus],
        terminal_event_id: Optional[str] = None,
        critical_handlers_completed: bool = False,
    ) -> tuple[TaskRecord, RunRecord, Optional[TaskStatus]]:
        with self._task_lock(task_id, f"finish-run:{run_id}"):
            task = self.get_task(task_id)
            run = self.get_run(task_id, run_id)
            if run.state.effective_outcome:
                return (
                    TaskRecord(task.state, task.task_path, task.state_path),
                    RunRecord(run.state, run.state_path),
                    TaskStatus(run.state.effective_outcome),
                )
            if task.state.active_run_id != run_id:
                raise InvalidTaskTransition(
                    f"Run is no longer active: {run_id}"
                )
            now = _utc_now()
            resolved_status = task_status
            if task.state.status == TaskStatus.CANCEL_REQUESTED:
                resolved_status = TaskStatus.CANCELLED

            requested_outcome = task_status
            if requested_outcome is None:
                requested_outcome = (
                    TaskStatus.SUCCEEDED if execution.success else TaskStatus.FAILED
                )
            effective_outcome = resolved_status or requested_outcome
            run.state.requested_outcome = requested_outcome.value
            run.state.effective_outcome = effective_outcome.value
            run.state.finalization_reason = (
                "cancel_request_won"
                if resolved_status == TaskStatus.CANCELLED
                and requested_outcome != TaskStatus.CANCELLED
                else "requested_outcome"
            )
            run.state.finalized_at = now
            if resolved_status is not None:
                run.state.terminal_event_id = (
                    terminal_event_id or f"event_{uuid.uuid4().hex}"
                )
                run.state.terminal_event_name = {
                    TaskStatus.SUCCEEDED: "task.completed",
                    TaskStatus.FAILED: "task.failed",
                    TaskStatus.CANCELLED: "task.cancelled",
                    TaskStatus.BLOCKED: "task.failed",
                }.get(effective_outcome)
                run.state.terminal_event_critical_completed = (
                    critical_handlers_completed
                )

            run.state.exit_code = execution.exit_code
            run.state.error_type = execution.error_type
            run.state.process_success = execution.process_success
            run.state.completion_evidence = (
                execution.completion_evidence.to_dict()
                if execution.completion_evidence is not None
                else None
            )
            run.state.box_evidence = normalize_box_evidence(execution.box_evidence)
            run.state.finished_at = execution.finished_at or now
            run.state.heartbeat_at = now
            if resolved_status == TaskStatus.CANCELLED or execution.error_type == "cancelled":
                run.state.status = RunStatus.CANCELLED
            elif execution.success:
                run.state.status = RunStatus.SUCCEEDED
            else:
                run.state.status = RunStatus.FAILED

            task.state.active_run_id = None
            task.state.updated_at = now
            if resolved_status is not None:
                if resolved_status not in ALLOWED_TRANSITIONS[task.state.status]:
                    raise InvalidTaskTransition(
                        f"Invalid transition: {task.state.status.value} -> "
                        f"{resolved_status.value}"
                    )
                task.state.status = resolved_status
                if resolved_status == TaskStatus.SUCCEEDED:
                    task.state.result = execution.stdout[-4000:]
                    task.state.error = None
                    task.state.completed_by = execution.agent
                else:
                    message = (
                        execution.stderr
                        or execution.error_type
                        or "Agent execution failed"
                    )[-4000:]
                    task.state.error = message
                    task.state.last_failure_type = execution.error_type
                    task.state.last_error_message = message[:1000]
                if resolved_status in TERMINAL_STATUSES:
                    task.state.completed_at = now

            atomic_write_json(run.state_path, run.state.to_dict())
            atomic_write_json(task.state_path, task.state.to_dict())
            if run.state.terminal_event_name:
                try:
                    self._ensure_terminal_outbox_unlocked(task.state, run.state)
                except (OSError, ValueError):
                    LOGGER.exception(
                        "Could not persist terminal outbox event %s",
                        run.state.terminal_event_id,
                    )
            return (
                TaskRecord(task.state, task.task_path, task.state_path),
                RunRecord(run.state, run.state_path),
                resolved_status,
            )

    def claim_terminal_event(self, task_id: str, run_id: str) -> Optional[str]:
        """Compatibility helper; delivery ownership now lives in the outbox."""
        with self._task_lock(task_id, f"terminal-event:{run_id}"):
            run = self.get_run(task_id, run_id)
            if not run.state.effective_outcome or run.state.terminal_event_emitted:
                return None
            self._ensure_terminal_outbox_unlocked(
                self.get_task(task_id).state, run.state
            )
            return run.state.terminal_event_id

    def ensure_terminal_outbox(
        self, task_id: str, run_id: str
    ) -> Optional[OutboxRecord]:
        with self._task_lock(task_id, f"ensure-outbox:{run_id}"):
            task = self.get_task(task_id)
            run = self.get_run(task_id, run_id)
            return self._ensure_terminal_outbox_unlocked(task.state, run.state)

    def reconcile_terminal_outboxes(self) -> tuple[int, List[OutboxIssue]]:
        rebuilt = 0
        issues: List[OutboxIssue] = []
        records, _ = self.scan_tasks()
        outbox = OutboxStore(self.project)
        for task in records:
            runs, _ = self.scan_runs(task.state.id)
            for run in runs:
                state = run.state
                if not state.terminal_event_id or not state.effective_outcome:
                    continue
                if task.state.active_run_id == state.run_id:
                    issues.append(
                        OutboxIssue(
                            self.project.project_name,
                            run.state_path,
                            "outbox_link",
                            "Terminal run is still active in task state; "
                            "outbox was not reconstructed",
                        )
                    )
                    continue
                try:
                    existing = outbox.get(state.terminal_event_id)
                except FileNotFoundError:
                    self.ensure_terminal_outbox(task.state.id, state.run_id)
                    rebuilt += 1
                    continue
                except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                    issues.append(
                        OutboxIssue(
                            self.project.project_name,
                            outbox.root / f"{state.terminal_event_id}.json",
                            "outbox_event",
                            str(error) or error.__class__.__name__,
                        )
                    )
                    continue
                if (
                    existing.delivery_status == "delivered"
                    and not state.terminal_event_emitted
                ):
                    self.mark_terminal_event_delivered(
                        task.state.id, state.run_id, state.terminal_event_id
                    )
        return rebuilt, issues

    def mark_terminal_event_delivered(
        self, task_id: str, run_id: str, event_id: str
    ) -> RunRecord:
        with self._task_lock(task_id, f"outbox-delivered:{run_id}"):
            run = self.get_run(task_id, run_id)
            if run.state.terminal_event_id != event_id:
                raise ValueError(
                    f"Terminal event identity mismatch: {task_id}/{run_id}"
                )
            if not run.state.terminal_event_emitted:
                run.state.terminal_event_emitted = True
                atomic_write_json(run.state_path, run.state.to_dict())
            return RunRecord(run.state, run.state_path)

    def _ensure_terminal_outbox_unlocked(
        self, task: TaskState, run: RunState
    ) -> Optional[OutboxRecord]:
        if not run.terminal_event_id or not run.effective_outcome:
            return None
        event_name = run.terminal_event_name or {
            TaskStatus.SUCCEEDED.value: "task.completed",
            TaskStatus.FAILED.value: "task.failed",
            TaskStatus.BLOCKED.value: "task.failed",
            TaskStatus.CANCELLED.value: "task.cancelled",
        }.get(run.effective_outcome)
        if not event_name:
            return None
        delivered = bool(run.terminal_event_emitted)
        record = OutboxRecord(
            schema_version=1,
            event_id=run.terminal_event_id,
            event_name=event_name,
            scope="project",
            project=task.project,
            task_id=task.id,
            run_id=run.run_id,
            agent=run.agent,
            created_at=run.finalized_at or run.finished_at or _utc_now(),
            payload={
                "run_id": run.run_id,
                "attempt": run.attempt,
                "status": run.effective_outcome,
                "error_type": run.error_type,
                "reason": run.finalization_reason,
                "workspace_id": run.workspace_id,
                "workspace_path": run.workspace_path,
                "branch": run.workspace_branch,
                "base_revision": run.workspace_base_revision,
                "process_success": run.process_success,
                "completion_evidence": run.completion_evidence,
                "box_evidence": normalize_box_evidence(run.box_evidence),
            },
            delivery_status="delivered" if delivered else "pending",
            delivery_attempts=0,
            delivered_at=run.finalized_at if delivered else None,
            critical_handlers_completed=(
                run.terminal_event_critical_completed
            ),
        )
        return OutboxStore(self.project).create(record)

    def update_state(
        self,
        task_id: str,
        status: TaskStatus,
        result: Optional[str] = None,
        error: Optional[str] = None,
    ) -> TaskRecord:
        with self._task_lock(task_id, f"transition:{status.value}"):
            record = self.get_task(task_id)
            state = record.state
            if status not in ALLOWED_TRANSITIONS[state.status]:
                raise InvalidTaskTransition(
                    f"Invalid transition: {state.status.value} -> {status.value}"
                )
            now = _utc_now()
            state.status = status
            state.result = result
            state.error = error
            state.updated_at = now
            if error:
                state.last_error_message = error[:1000]
            if status in TERMINAL_STATUSES:
                state.completed_at = now
                state.active_run_id = None
            elif status == TaskStatus.QUEUED:
                state.completed_at = None
                state.active_run_id = None
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def mark_running(self, task_id: str, agent: str) -> TaskRecord:
        return self.begin_attempt(task_id, agent)

    def mark_succeeded(self, task_id: str, result: Optional[str] = None) -> TaskRecord:
        return self.update_state(task_id, TaskStatus.SUCCEEDED, result=result)

    def mark_failed(self, task_id: str, error: str) -> TaskRecord:
        return self.update_state(task_id, TaskStatus.FAILED, error=error)

    def mark_blocked(self, task_id: str, error: str) -> TaskRecord:
        return self.update_state(task_id, TaskStatus.BLOCKED, error=error)

    def schedule_retry(
        self,
        task_id: str,
        *,
        max_retries: int,
        delay_seconds: float,
        error_type: Optional[str],
    ) -> TaskRecord:
        with self._task_lock(task_id, "schedule-retry"):
            record = self.get_task(task_id)
            state = record.state
            if state.status not in {
                TaskStatus.FAILED,
                TaskStatus.BLOCKED,
                TaskStatus.RUNNING,
            }:
                raise InvalidTaskTransition(
                    f"Cannot schedule retry from {state.status.value}"
                )
            if state.retry_count >= max_retries:
                raise RetryLimitReached(
                    f"Retry limit reached: {state.retry_count}/{max_retries}"
                )
            now = datetime.now(timezone.utc)
            state.status = TaskStatus.RETRY_WAIT
            state.retry_count += 1
            state.max_retries = max_retries
            state.next_retry_at = (
                now + timedelta(seconds=max(0.0, delay_seconds))
            ).isoformat()
            state.updated_at = now.isoformat()
            state.completed_at = None
            state.active_run_id = None
            state.last_failure_type = error_type
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def activate_retry(self, task_id: str) -> TaskRecord:
        with self._task_lock(task_id, "activate-retry"):
            record = self.get_task(task_id)
            state = record.state
            if state.status != TaskStatus.RETRY_WAIT:
                raise InvalidTaskTransition(
                    f"Cannot activate retry from {state.status.value}"
                )
            state.status = TaskStatus.QUEUED
            state.next_retry_at = None
            state.updated_at = _utc_now()
            state.error = None
            state.completed_at = None
            state.active_run_id = None
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def manual_retry(self, task_id: str) -> TaskRecord:
        with self._task_lock(task_id, "manual-retry"):
            record = self.get_task(task_id)
            state = record.state
            if state.status not in {TaskStatus.FAILED, TaskStatus.BLOCKED}:
                raise InvalidTaskTransition(
                    f"Cannot retry task from {state.status.value}"
                )
            state.status = TaskStatus.QUEUED
            state.retry_count += 1
            state.next_retry_at = None
            state.updated_at = _utc_now()
            state.completed_at = None
            state.active_run_id = None
            state.error = None
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def requeue_for_review(self, task_id: str, feedback: str) -> TaskRecord:
        feedback = feedback.strip()
        if not feedback:
            raise ValueError("Rework feedback is required")
        with self._task_lock(task_id, "review-rework"):
            record = self.get_task(task_id)
            state = record.state
            if state.status != TaskStatus.SUCCEEDED:
                raise InvalidTaskTransition(
                    f"Cannot request review rework from {state.status.value}"
                )
            state.status = TaskStatus.QUEUED
            state.rework_count += 1
            state.review_feedback = feedback[:2000]
            state.updated_at = _utc_now()
            state.completed_at = None
            state.active_run_id = None
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def request_cancel(self, task_id: str) -> tuple[TaskRecord, bool]:
        with self._task_lock(task_id, "request-cancel"):
            record = self.get_task(task_id)
            state = record.state
            if state.status == TaskStatus.CANCEL_REQUESTED:
                return record, False
            if state.status != TaskStatus.RUNNING:
                raise InvalidTaskTransition(
                    f"Cannot cancel task from {state.status.value}"
                )
            now = _utc_now()
            state.status = TaskStatus.CANCEL_REQUESTED
            state.updated_at = now
            if state.active_run_id:
                try:
                    run = self.get_run(task_id, state.active_run_id)
                except TaskNotFoundError:
                    run = None
                if run:
                    run.state.status = RunStatus.CANCEL_REQUESTED
                    run.state.heartbeat_at = now
                    atomic_write_json(run.state_path, run.state.to_dict())
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path), True

    def complete_cancel(self, task_id: str) -> TaskRecord:
        with self._task_lock(task_id, "complete-cancel"):
            record = self.get_task(task_id)
            state = record.state
            if state.status == TaskStatus.CANCELLED:
                return record
            if state.status != TaskStatus.CANCEL_REQUESTED:
                raise InvalidTaskTransition(
                    f"Cannot complete cancel from {state.status.value}"
                )
            now = _utc_now()
            run_id = state.active_run_id
            run = None
            if run_id:
                try:
                    run = self.get_run(task_id, run_id)
                except TaskNotFoundError:
                    run = None
                if run:
                    run.state.status = RunStatus.CANCELLED
                    run.state.finished_at = now
                    run.state.heartbeat_at = now
                    run.state.error_type = "cancelled"
                    run.state.requested_outcome = TaskStatus.CANCELLED.value
                    run.state.effective_outcome = TaskStatus.CANCELLED.value
                    run.state.finalization_reason = "recovered_cancel_request"
                    run.state.finalized_at = now
                    run.state.terminal_event_id = (
                        run.state.terminal_event_id or f"event_{uuid.uuid4().hex}"
                    )
                    run.state.terminal_event_name = "task.cancelled"
                    atomic_write_json(run.state_path, run.state.to_dict())
            state.status = TaskStatus.CANCELLED
            state.active_run_id = None
            state.updated_at = now
            state.completed_at = now
            state.last_failure_type = "cancelled"
            state.last_error_message = "Cancelled by operator"
            state.error = state.last_error_message
            atomic_write_json(record.state_path, state.to_dict())
            if run_id and run:
                try:
                    self._ensure_terminal_outbox_unlocked(state, run.state)
                except (OSError, ValueError):
                    LOGGER.exception(
                        "Could not persist recovered cancellation outbox %s",
                        run.state.terminal_event_id,
                    )
            return TaskRecord(state, record.task_path, record.state_path)

    def resume(self, task_id: str) -> TaskRecord:
        with self._task_lock(task_id, "resume"):
            record = self.get_task(task_id)
            state = record.state
            if state.status not in {TaskStatus.BLOCKED, TaskStatus.CANCELLED}:
                raise InvalidTaskTransition(
                    f"Cannot resume task from {state.status.value}"
                )
            state.status = TaskStatus.QUEUED
            state.active_run_id = None
            state.next_retry_at = None
            state.updated_at = _utc_now()
            state.completed_at = None
            state.error = None
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def recover_orphan(
        self,
        task_id: str,
        *,
        policy: str,
        max_retries: int,
        retry_delay_seconds: float,
    ) -> TaskRecord:
        with self._task_lock(task_id, "recover-orphan"):
            record = self.get_task(task_id)
            state = record.state
            if state.status != TaskStatus.RUNNING:
                raise InvalidTaskTransition(
                    f"Cannot recover orphan from {state.status.value}"
                )
            now = datetime.now(timezone.utc)
            run_id = state.active_run_id
            if run_id:
                try:
                    run = self.get_run(task_id, run_id)
                except TaskNotFoundError:
                    run = None
                if run:
                    run.state.status = RunStatus.ORPHANED
                    run.state.finished_at = now.isoformat()
                    run.state.heartbeat_at = now.isoformat()
                    run.state.error_type = "orphaned"
                    atomic_write_json(run.state_path, run.state.to_dict())

            state.active_run_id = None
            state.updated_at = now.isoformat()
            state.last_failure_type = "orphaned"
            state.last_error_message = "Execution owner disappeared after stale heartbeat"
            state.error = state.last_error_message
            if policy == "retry" and state.retry_count < max_retries:
                state.status = TaskStatus.RETRY_WAIT
                state.retry_count += 1
                state.max_retries = max_retries
                state.next_retry_at = (
                    now + timedelta(seconds=max(0.0, retry_delay_seconds))
                ).isoformat()
                state.completed_at = None
            else:
                state.status = TaskStatus.BLOCKED
                state.next_retry_at = None
                state.completed_at = now.isoformat()
            atomic_write_json(record.state_path, state.to_dict())
            return TaskRecord(state, record.task_path, record.state_path)

    def _run_path(self, task_id: str, run_id: str) -> Path:
        if not RUN_ID_PATTERN.fullmatch(run_id):
            raise ProjectBoundaryError(f"Invalid run id: {run_id!r}")
        return self._task_directory(task_id) / "runs" / f"{run_id}.json"

    def _task_lock(self, task_id: str, action: str):
        return self.lock_manager.task_lock(
            task_id,
            owner=f"task-store:{action}",
            timeout_seconds=self.lock_timeout_seconds,
            stale_after_seconds=self.stale_lock_seconds,
        )

    @staticmethod
    def _validated_capabilities(values: Iterable[str], field_name: str) -> Tuple[str, ...]:
        if isinstance(values, (str, bytes)):
            raise ValueError(f"{field_name} must be a capability list")
        parsed = parse_agent_capabilities(
            values, field_name=field_name, allow_empty=True
        )
        return tuple(item.value for item in parsed)

    @staticmethod
    def _validated_agents(values: Iterable[str], field_name: str) -> Tuple[str, ...]:
        if isinstance(values, (str, bytes)):
            raise ValueError(f"{field_name} must be an agent list")
        selected = tuple(values)
        if not all(isinstance(item, str) and TASK_ID_PATTERN.fullmatch(item) for item in selected):
            raise ValueError(f"{field_name} contains an invalid agent key")
        if "auto" in selected:
            raise ValueError(f"{field_name} cannot contain auto")
        if len(selected) != len(set(selected)):
            raise ValueError(f"{field_name} contains duplicates")
        return selected

    @classmethod
    def _validate_routing_state(cls, state: TaskState) -> None:
        cls._validated_capabilities(
            state.required_capabilities, "required_capabilities"
        )
        cls._validated_capabilities(
            state.preferred_capabilities, "preferred_capabilities"
        )
        cls._validated_agents(state.excluded_agents, "excluded_agents")
        from virtuoso.agents.roles import parse_agent_roles
        parse_agent_roles(state.preferred_roles,field_name="preferred_roles")
        if state.task_category not in {"primary_task","support_task"}:
            raise ValueError("Invalid task category")
        if state.delegation_depth<0:
            raise ValueError("Invalid delegation depth")
        if state.task_category=="support_task" and not all((state.parent_task_id,state.delegation_id,state.approved_delegation_spec_id)):
            raise ValueError("Support task linkage is incomplete")
        if state.routing_mode not in {"explicit", "automatic"}:
            raise ValueError(f"Invalid routing mode: {state.routing_mode}")
        suggestion_id = state.accepted_requirement_suggestion_id
        decision_id = state.accepted_requirement_decision_id
        if bool(suggestion_id) != bool(decision_id):
            raise ValueError("Accepted advisory links must be recorded together")
        if suggestion_id and (
            not TASK_ID_PATTERN.fullmatch(suggestion_id)
            or not suggestion_id.startswith("suggestion_")
        ):
            raise ValueError("Accepted advisory suggestion id is invalid")
        if decision_id and (
            not TASK_ID_PATTERN.fullmatch(decision_id)
            or not decision_id.startswith("decision_")
        ):
            raise ValueError("Accepted advisory decision id is invalid")
        plan_values = (state.goal_id, state.plan_id, state.plan_version_id, state.plan_version, state.plan_node_id)
        if any(item is not None for item in plan_values) and not all(item is not None for item in plan_values):
            raise ValueError("Plan task linkage is incomplete")
        for value in (state.goal_id, state.plan_id, state.plan_version_id, state.plan_node_id):
            if value is not None and not TASK_ID_PATTERN.fullmatch(value):
                raise ValueError("Plan task linkage contains invalid identity")
        if state.dependency_state not in {None, "waiting", "ready", "blocked"}:
            raise ValueError("Dependency state is invalid")
