"""Application service shared by CLI, Web, and Telegram gateways."""

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, List, Optional

from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.scripts.registry import ScriptRegistry
from virtuoso.scripts.runner import ScriptRunner
from virtuoso.storage.audit import AuditLogger
from virtuoso.storage.filesystem import atomic_write_bytes
from virtuoso.storage.locking import LockManager, LockTimeoutError
from virtuoso.storage.lease import SupervisorLease
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.runtime import RuntimeStore
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.task_store import (
    InvalidTaskTransition,
    TaskNotFoundError,
    TaskStore,
)
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.vcs.base import VCSAdapter

from .events import (
    HANDOFF_CREATED,
    PROJECT_CREATED,
    TASK_COMPLETED,
    TASK_CANCELLED,
    TASK_CANCEL_REQUESTED,
    TASK_CREATED,
    TASK_FAILED,
    TASK_ORPHANED,
    TASK_RECOVERED,
    TASK_RESUMED,
    TASK_RETRIED,
    TASK_RETRY_SCHEDULED,
    TASK_STARTED,
    EventDispatcher,
)
from .models import (
    RETRYABLE_ERROR_TYPES,
    Event,
    ExecutionResult,
    RunState,
    TaskState,
    TaskStatus,
    WorkspaceState,
)
from .orchestrator import OrchestrationOutcome, Orchestrator
from .outbox import EventOutboxReconciler
from .supervisor import DurableRunTracker
from .workspaces import TaskWorkspaceManager, WorkspaceError


ALL_EVENTS = (
    PROJECT_CREATED,
    TASK_CREATED,
    TASK_STARTED,
    TASK_FAILED,
    TASK_COMPLETED,
    TASK_CANCEL_REQUESTED,
    TASK_CANCELLED,
    TASK_RETRY_SCHEDULED,
    TASK_RETRIED,
    TASK_RESUMED,
    TASK_ORPHANED,
    TASK_RECOVERED,
    HANDOFF_CREATED,
)
LOGGER = logging.getLogger(__name__)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def generate_project_slug(text: str) -> str:
    text = text.translate(str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU"))
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    cleaned = re.sub(r"[^a-z0-9\s-]", "", ascii_text)
    words = [word for word in cleaned.split() if len(word) > 2]
    slug = "-".join(words[:4])
    return slug or f"project-{datetime.now().strftime('%M%S')}"


@dataclass(frozen=True)
class TaskSubmission:
    project: str
    task_id: str
    agent: str
    task_path: Path
    asset_path: Optional[Path] = None


@dataclass(frozen=True)
class TaskDetails:
    state: TaskState
    runs: List[RunState]
    active_run: Optional[RunState] = None
    workspaces: List[WorkspaceState] = field(default_factory=list)

    def to_dict(self):
        payload = self.state.to_dict()
        latest_workspace = max(
            self.workspaces,
            key=lambda item: (item.attempt, item.created_at),
            default=None,
        )
        payload.update(
            {
                "selected_agent": self.state.requested_agent or self.state.agent,
                "current_agent": self.state.agent,
                "attempt_count": self.state.attempt,
                "last_error": self.state.last_error_message or self.state.error,
                "active_pid": self.active_run.pid if self.active_run else None,
                "last_heartbeat": (
                    self.active_run.heartbeat_at if self.active_run else None
                ),
                "runs": [run.to_dict() for run in self.runs],
                "workspace": (
                    latest_workspace.to_dict() if latest_workspace else None
                ),
                "workspaces": [item.to_dict() for item in self.workspaces],
            }
        )
        return payload


class CoordinationService:
    def __init__(
        self,
        *,
        repository_root: Path,
        projects_root: Path,
        agent_registry: AgentRegistry,
        plugin_roots: Iterable[Path] = (),
        vcs: Optional[VCSAdapter] = None,
        max_upload_bytes: int = 10 * 1024 * 1024,
        lock_timeout_seconds: float = 5.0,
        stale_lock_seconds: float = 3600.0,
        heartbeat_seconds: float = 30.0,
        cancel_grace_seconds: float = 5.0,
        max_retries: int = 0,
        retry_delay_seconds: float = 30.0,
        orphan_policy: str = "blocked",
        event_outbox_retry_seconds: float = 30.0,
        workspace_mode: str = "shared",
        workspace_manager: Optional[TaskWorkspaceManager] = None,
    ) -> None:
        self.repository_root = Path(repository_root).resolve()
        self.projects_root = Path(projects_root).resolve()
        self.projects_root.mkdir(parents=True, exist_ok=True)
        self.agent_registry = agent_registry
        self.script_registry = ScriptRegistry(plugin_roots)
        self.script_registry.discover()
        self.script_runner = ScriptRunner()
        self.vcs = vcs
        self.max_upload_bytes = max_upload_bytes
        self.lock_timeout_seconds = lock_timeout_seconds
        self.stale_lock_seconds = stale_lock_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.cancel_grace_seconds = cancel_grace_seconds
        self.max_retries = max_retries
        self.retry_delay_seconds = retry_delay_seconds
        self.orphan_policy = orphan_policy
        self.event_outbox_retry_seconds = event_outbox_retry_seconds
        if workspace_mode not in {"shared", "worktree"}:
            raise ValueError(f"Unsupported workspace mode: {workspace_mode}")
        if workspace_mode == "worktree" and workspace_manager is None:
            raise ValueError("Worktree mode requires a workspace manager")
        self.workspace_mode = workspace_mode
        self.workspace_manager = workspace_manager
        self.runtime = RuntimeStore(self.projects_root)

    def agent_definitions(self) -> List[AgentDefinition]:
        return self.agent_registry.definitions()

    def list_projects(self) -> List[str]:
        names = sorted(
            path.name
            for path in self.projects_root.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        )
        for name in names:
            ProjectStore.from_name(self.projects_root, name)
        return names

    def ensure_project(self, project_name: str) -> str:
        return ProjectStore.from_name(self.projects_root, project_name).project_name

    def read_context(self, project_name: str) -> str:
        project = ProjectStore.from_name(self.projects_root, project_name)
        return project.context_path.read_text(encoding="utf-8")

    def list_tasks(self, project_name: Optional[str] = None) -> List[TaskDetails]:
        projects = [project_name] if project_name else self.list_projects()
        details: List[TaskDetails] = []
        for name in projects:
            project = ProjectStore.from_name(self.projects_root, name)
            tasks = TaskStore(project)
            records, issues = tasks.scan_tasks()
            self.record_storage_issues(issues)
            for record in records:
                details.append(self._task_details(tasks, record.state.id))
        return sorted(
            details,
            key=lambda item: item.state.updated_at or item.state.created_at,
            reverse=True,
        )

    def get_task(self, project_name: str, task_id: str) -> TaskDetails:
        project = ProjectStore.from_name(self.projects_root, project_name)
        return self._task_details(TaskStore(project), task_id)

    def find_task(self, task_id: str) -> TaskDetails:
        for project_name in self.list_projects():
            try:
                return self.get_task(project_name, task_id)
            except TaskNotFoundError:
                continue
        raise TaskNotFoundError(task_id)

    def _task_details(self, tasks: TaskStore, task_id: str) -> TaskDetails:
        record = tasks.get_task(task_id)
        run_records, issues = tasks.scan_runs(task_id)
        self.record_storage_issues(issues)
        runs = [item.state for item in run_records]
        active = next(
            (
                run
                for run in runs
                if run.run_id == record.state.active_run_id
            ),
            None,
        )
        workspace_records, workspace_issues = WorkspaceStore(
            tasks.project
        ).scan(task_id)
        self.record_storage_issues(workspace_issues)
        return TaskDetails(record.state, runs, active, workspace_records)

    def list_workspaces(self, project_name: Optional[str] = None):
        projects = [project_name] if project_name else self.list_projects()
        records = []
        for name in projects:
            project = ProjectStore.from_name(self.projects_root, name)
            selected, issues = WorkspaceStore(project).scan()
            self.record_storage_issues(issues)
            records.extend(selected)
        return sorted(
            records,
            key=lambda item: (item.created_at, item.workspace_id),
            reverse=True,
        )

    def validate_run_workspace(
        self, project: ProjectStore, run: RunState
    ) -> bool:
        if self.workspace_mode != "worktree" or not run.workspace_id:
            return True
        records, issues = WorkspaceStore(project).scan(run.task_id)
        self.record_storage_issues(issues)
        workspace = next(
            (item for item in records if item.workspace_id == run.workspace_id),
            None,
        )
        if workspace is None:
            self.runtime.record_issue(
                project=project.project_name,
                path=f"{project.project_name}/.ai/tasks/{run.task_id}/workspaces",
                record_type="workspace_state",
                error=f"Workspace record missing for active run {run.run_id}",
            )
            return False
        manager = self.workspace_manager
        if manager is None:
            return False
        try:
            manager.validate_workspace(project, workspace)
        except WorkspaceError as error:
            self.runtime.record_issue(
                project=project.project_name,
                path=workspace.path,
                record_type="workspace_state",
                error=str(error),
            )
            return False
        return True

    def list_issues(self):
        self.list_tasks()
        deliveries = self.list_outbox_events()
        issues = self.runtime.read_issues()
        issues.extend(
            {
                "schema_version": 1,
                "issue_id": f"outbox:{item['event_id']}",
                "key": f"{item['project']}:event_delivery:{item['event_id']}",
                "project": item["project"],
                "path": item["path"],
                "record_type": "event_delivery",
                "error": item["last_error"],
                "first_seen_at": item["created_at"],
                "last_seen_at": item["last_attempt_at"] or item["created_at"],
            }
            for item in deliveries
            if item["delivery_status"] == "pending" and item["last_error"]
        )
        return sorted(
            issues,
            key=lambda item: item.get("last_seen_at", ""),
            reverse=True,
        )

    def list_outbox_events(self, project_name: Optional[str] = None):
        projects = [project_name] if project_name else self.list_projects()
        summaries = []
        for name in projects:
            project = ProjectStore.from_name(self.projects_root, name)
            records, issues = OutboxStore(project).scan()
            self.record_storage_issues(issues)
            for record in records:
                summaries.append(
                    {
                        "event_id": record.event_id,
                        "event_name": record.event_name,
                        "project": record.project,
                        "task_id": record.task_id,
                        "run_id": record.run_id,
                        "delivery_status": record.delivery_status,
                        "delivery_attempts": record.delivery_attempts,
                        "created_at": record.created_at,
                        "last_attempt_at": record.last_attempt_at,
                        "delivered_at": record.delivered_at,
                        "last_error": record.last_error,
                        "path": (
                            project.ai_dir
                            / "outbox"
                            / f"{record.event_id}.json"
                        ).relative_to(self.projects_root).as_posix(),
                    }
                )
        return sorted(
            summaries, key=lambda item: item["created_at"], reverse=True
        )

    def get_outbox_health(self, project_name: Optional[str] = None):
        records = self.list_outbox_events(project_name)
        pending = [item for item in records if item["delivery_status"] == "pending"]
        failed = [item for item in pending if item["last_error"]]
        return {
            "pending_events": len(pending),
            "failed_deliveries": len(failed),
            "oldest_pending": min(
                (item["created_at"] for item in pending), default=None
            ),
        }

    def get_supervisor_health(self):
        health = self.runtime.read_health()
        observer = SupervisorLease(
            self.runtime.lease_path,
            owner_id="health-observer",
            timeout_seconds=1,
        )
        lease = observer.inspect()
        healthy = bool(lease and SupervisorLease.is_healthy(lease))
        if healthy:
            state = health.get("state", "active")
            if health.get("owner_id") != lease.owner_id:
                state = "active"
            health.update(
                {
                    "state": state,
                    "owner_id": lease.owner_id,
                    "pid": lease.pid,
                    "started_at": lease.started_at,
                    "heartbeat_at": lease.heartbeat_at,
                    "lease_expires_at": lease.lease_expires_at,
                }
            )
        else:
            health["state"] = "offline"
            health["lease_expires_at"] = (
                lease.lease_expires_at if lease else None
            )
        health["queued_count"] = sum(
            item.state.status == TaskStatus.QUEUED for item in self.list_tasks()
        )
        return health

    def record_storage_issues(self, issues) -> None:
        for issue in issues:
            try:
                display_path = issue.path.relative_to(self.projects_root).as_posix()
            except ValueError:
                display_path = issue.path.name
            self.runtime.record_issue(
                project=issue.project,
                path=display_path,
                record_type=issue.record_type,
                error=issue.error,
            )

    def submit_task(
        self,
        description: str,
        *,
        agent: Optional[str] = None,
        project_name: Optional[str] = None,
        source: str = "CLI",
        asset_name: Optional[str] = None,
        asset_content: Optional[bytes] = None,
    ) -> TaskSubmission:
        if not description.strip():
            raise ValueError("Task description must not be empty")
        agent_key = agent or self.agent_registry.default_agent
        self.agent_registry.get_definition(agent_key)
        if asset_content is not None and len(asset_content) > self.max_upload_bytes:
            raise ValueError(f"Upload exceeds {self.max_upload_bytes} byte limit")
        selected_project = project_name or generate_project_slug(description)
        project_path = self.projects_root / selected_project
        project_existed = project_path.exists()
        project = ProjectStore.from_name(self.projects_root, selected_project)
        tasks = TaskStore(project)
        task_id = tasks.generate_task_id()
        lock_manager = LockManager(project.ai_dir)

        with lock_manager.project_lock(
            owner=f"submit:{task_id}",
            timeout_seconds=self.lock_timeout_seconds,
            stale_after_seconds=self.stale_lock_seconds,
        ):
            stored_asset = None
            if asset_content is not None:
                safe_name = Path(asset_name or "upload.bin").name
                stored_asset = project.resolve_asset(f"{task_id}_{safe_name}")
                atomic_write_bytes(stored_asset, asset_content)

            asset_reference = (
                stored_asset.relative_to(project.project_path).as_posix()
                if stored_asset
                else "Yok"
            )
            markdown = (
                f"# Task {task_id}\n"
                f"- **Project:** {project.project_name}\n"
                f"- **Agent:** {agent_key}\n"
                f"- **Asset:** {asset_reference}\n"
                f"- **Source:** {source}\n\n"
                f"## Görev\n{description}\n"
            )
            record = tasks.create_task(
                markdown,
                agent=agent_key,
                task_id=task_id,
                max_retries=self.max_retries,
            )
            dispatcher = self._dispatcher(project)
            if not project_existed:
                dispatcher.emit(
                    Event(PROJECT_CREATED, _utc_now(), project.project_name)
                )
            dispatcher.emit(
                Event(
                    TASK_CREATED,
                    _utc_now(),
                    project.project_name,
                    task_id=task_id,
                    agent=agent_key,
                    payload={"source": source, "asset": asset_reference},
                )
            )
        return TaskSubmission(
            project.project_name,
            task_id,
            agent_key,
            record.task_path,
            stored_asset,
        )

    def execute_task(
        self,
        project_name: str,
        task_id: str,
        agent: Optional[str] = None,
        *,
        supervisor_id: Optional[str] = None,
        on_run_started: Optional[Callable[[str], None]] = None,
        on_process_started: Optional[Callable[[str, int], None]] = None,
    ) -> OrchestrationOutcome:
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks = TaskStore(project)
        record = tasks.get_task(task_id)
        agent_key = agent or record.state.agent or self.agent_registry.default_agent
        dispatcher = self._dispatcher(project)
        if self.workspace_mode == "worktree":
            return self._execute_worktree_task(
                project,
                tasks,
                record,
                agent_key,
                dispatcher,
                supervisor_id=supervisor_id,
                on_run_started=on_run_started,
                on_process_started=on_process_started,
            )
        lock_manager = LockManager(project.ai_dir)
        try:
            with lock_manager.project_lock(
                owner=f"execute:{task_id}:{agent_key}",
                timeout_seconds=self.lock_timeout_seconds,
                stale_after_seconds=self.stale_lock_seconds,
            ):
                claimed = tasks.get_task(task_id)
                if claimed.state.status != TaskStatus.QUEUED:
                    result = ExecutionResult(
                        False,
                        agent_key,
                        None,
                        stderr=(
                            "Task is not runnable: "
                            f"{claimed.state.status.value}"
                        ),
                        error_type="task_not_runnable",
                        started_at=_utc_now(),
                        finished_at=_utc_now(),
                    )
                    return OrchestrationOutcome(
                        False, agent_key, None, result, [result]
                    )
                return self._run_claimed_task(
                    project,
                    tasks,
                    record,
                    agent_key,
                    dispatcher,
                    supervisor_id=supervisor_id,
                    on_run_started=on_run_started,
                    on_process_started=on_process_started,
                )
        except LockTimeoutError as error:
            current = tasks.get_task(task_id)
            if current.state.status == TaskStatus.QUEUED:
                tasks.mark_blocked(task_id, str(error))
            result = ExecutionResult(
                False,
                agent_key,
                None,
                stderr=str(error),
                error_type="lock_timeout",
                started_at=_utc_now(),
                finished_at=_utc_now(),
            )
            dispatcher.emit(
                Event(
                    TASK_FAILED,
                    _utc_now(),
                    project.project_name,
                    task_id=task_id,
                    agent=agent_key,
                    payload={"status": "blocked", "error_type": "lock_timeout"},
                )
            )
            return OrchestrationOutcome(False, agent_key, None, result, [result])

    def _execute_worktree_task(
        self,
        project: ProjectStore,
        tasks: TaskStore,
        record,
        agent_key: str,
        dispatcher: EventDispatcher,
        *,
        supervisor_id: Optional[str],
        on_run_started: Optional[Callable[[str], None]],
        on_process_started: Optional[Callable[[str, int], None]],
    ) -> OrchestrationOutcome:
        try:
            claimed = tasks.claim_for_workspace(record.state.id, agent_key)
        except InvalidTaskTransition:
            return self._not_runnable_outcome(
                tasks, record.state.id, agent_key
            )
        manager = self.workspace_manager
        if manager is None:  # validated at construction; defensive boundary
            raise RuntimeError("Workspace manager is unavailable")
        try:
            workspace = manager.create_workspace(
                project,
                record.state.id,
                claimed.state.attempt + 1,
                owner_supervisor_id=supervisor_id,
            )
        except WorkspaceError as error:
            tasks.block_workspace_failure(
                record.state.id, str(error), error.error_type
            )
            result = ExecutionResult(
                False,
                agent_key,
                None,
                stderr=str(error),
                error_type=error.error_type,
                started_at=_utc_now(),
                finished_at=_utc_now(),
            )
            dispatcher.emit(
                Event(
                    TASK_FAILED,
                    _utc_now(),
                    project.project_name,
                    task_id=record.state.id,
                    agent=agent_key,
                    payload={
                        "status": "blocked",
                        "error_type": error.error_type,
                    },
                )
            )
            return OrchestrationOutcome(False, agent_key, None, result, [result])
        return self._run_claimed_task(
            project,
            tasks,
            record,
            agent_key,
            dispatcher,
            supervisor_id=supervisor_id,
            on_run_started=on_run_started,
            on_process_started=on_process_started,
            workspace=workspace,
        )

    def _run_claimed_task(
        self,
        project: ProjectStore,
        tasks: TaskStore,
        record,
        agent_key: str,
        dispatcher: EventDispatcher,
        *,
        supervisor_id: Optional[str],
        on_run_started: Optional[Callable[[str], None]],
        on_process_started: Optional[Callable[[str, int], None]],
        workspace: Optional[WorkspaceState] = None,
    ) -> OrchestrationOutcome:
        manager = self.workspace_manager

        def run_started(run_id: str) -> None:
            if workspace is not None and manager is not None:
                manager.mark_in_use(
                    project, record.state.id, workspace.workspace_id, run_id
                )
            if on_run_started:
                on_run_started(run_id)

        execution_path = (
            manager.workspace_path(workspace)
            if workspace is not None and manager is not None
            else None
        )
        tracker = DurableRunTracker(
            heartbeat_seconds=self.heartbeat_seconds,
            cancel_grace_seconds=self.cancel_grace_seconds,
            supervisor_id=supervisor_id,
            workspace_id=workspace.workspace_id if workspace else None,
            workspace_path=workspace.path if workspace else None,
            workspace_branch=workspace.branch if workspace else None,
            workspace_base_revision=workspace.base_revision if workspace else None,
            on_run_started=run_started,
            on_process_started=on_process_started,
        )
        try:
            outcome = Orchestrator(
                self.agent_registry,
                event_dispatcher=dispatcher,
                run_tracker=tracker,
            ).execute_task(
                tasks,
                record.state.id,
                agent_key,
                execution_path=execution_path,
            )
        finally:
            if workspace is not None and manager is not None:
                try:
                    completed_workspace = manager.complete_workspace(
                        project, record.state.id, workspace.workspace_id
                    )
                    if completed_workspace.status.value == "invalid":
                        self.runtime.record_issue(
                            project=project.project_name,
                            path=completed_workspace.path,
                            record_type="workspace_state",
                            error=(
                                completed_workspace.last_error
                                or "Workspace diff collection failed"
                            ),
                        )
                except WorkspaceError as error:
                    LOGGER.exception(
                        "Workspace finalization failed for %s", workspace.workspace_id
                    )
                    self.runtime.record_issue(
                        project=project.project_name,
                        path=workspace.path,
                        record_type="workspace_state",
                        error=str(error),
                    )
        completing_agent = outcome.completed_by or outcome.result.agent
        summary = (
            f"`{record.task_path}` görevi {completing_agent} tarafından tamamlandı."
            if outcome.success
            else f"`{record.task_path}` görevi başarısız: {outcome.result.error_type}."
        )
        project.update_handoff(completing_agent, summary)
        dispatcher.emit(
            Event(
                HANDOFF_CREATED,
                _utc_now(),
                project.project_name,
                task_id=record.state.id,
                agent=completing_agent,
                payload={
                    "success": outcome.success,
                    "workspace_id": workspace.workspace_id if workspace else None,
                },
            )
        )
        return outcome

    @staticmethod
    def _not_runnable_outcome(
        tasks: TaskStore, task_id: str, agent_key: str
    ) -> OrchestrationOutcome:
        current = tasks.get_task(task_id)
        result = ExecutionResult(
            False,
            agent_key,
            None,
            stderr=f"Task is not runnable: {current.state.status.value}",
            error_type="task_not_runnable",
            started_at=_utc_now(),
            finished_at=_utc_now(),
        )
        return OrchestrationOutcome(False, agent_key, None, result, [result])

    def retry_task(self, project_name: str, task_id: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        record = TaskStore(project).manual_retry(task_id)
        self._dispatcher(project).emit(
            Event(
                TASK_RETRIED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=record.state.requested_agent or record.state.agent,
                payload={"retry_count": record.state.retry_count, "manual": True},
            )
        )
        return record

    def cancel_task(self, project_name: str, task_id: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        record, changed = TaskStore(project).request_cancel(task_id)
        if changed:
            self._dispatcher(project).emit(
                Event(
                    TASK_CANCEL_REQUESTED,
                    _utc_now(),
                    project.project_name,
                    task_id=task_id,
                    agent=record.state.agent,
                    payload={"run_id": record.state.active_run_id},
                )
            )
        return record

    def complete_cancel(self, project_name: str, task_id: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks = TaskStore(project)
        before = tasks.get_task(task_id).state
        run_id = before.active_run_id
        record = tasks.complete_cancel(task_id)
        if run_id:
            terminal = tasks.ensure_terminal_outbox(task_id, run_id)
            if terminal is not None:
                EventOutboxReconciler(
                    tasks,
                    self._dispatcher(project),
                    retry_seconds=0,
                ).deliver(terminal.event_id)
        elif before.status != TaskStatus.CANCELLED:
            event = Event(
                TASK_CANCELLED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=record.state.agent,
                payload={"recovered": True, "run_id": run_id},
            )
            self._dispatcher(project).emit(event)
        return record

    def reconcile_events(
        self,
        project_name: Optional[str] = None,
        *,
        limit: int = 50,
        force: bool = False,
    ):
        projects = [project_name] if project_name else self.list_projects()
        summaries = []
        remaining = max(0, limit)
        for name in projects:
            if remaining <= 0:
                break
            project = ProjectStore.from_name(self.projects_root, name)
            tasks = TaskStore(project)
            try:
                result = EventOutboxReconciler(
                    tasks,
                    self._dispatcher(project),
                    retry_seconds=self.event_outbox_retry_seconds,
                ).reconcile(limit=remaining, force=force)
                self.record_storage_issues(result.issues)
                summaries.append((name, result))
                remaining -= result.attempted
            except Exception as error:
                LOGGER.exception("Event reconciliation failed for %s", name)
                self.runtime.record_issue(
                    project=name,
                    path=f"{name}/.ai/outbox",
                    record_type="event_delivery",
                    error=str(error),
                )
        return summaries

    def resume_task(self, project_name: str, task_id: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        record = TaskStore(project).resume(task_id)
        self._dispatcher(project).emit(
            Event(
                TASK_RESUMED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=record.state.requested_agent or record.state.agent,
                payload={"attempt": record.state.attempt},
            )
        )
        return record

    def schedule_automatic_retry(
        self,
        project_name: str,
        task_id: str,
        error_type: Optional[str],
    ) -> bool:
        if error_type not in RETRYABLE_ERROR_TYPES or self.max_retries <= 0:
            return False
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks = TaskStore(project)
        try:
            record = tasks.schedule_retry(
                task_id,
                max_retries=self.max_retries,
                delay_seconds=self.retry_delay_seconds,
                error_type=error_type,
            )
        except (ValueError,):
            return False
        self._dispatcher(project).emit(
            Event(
                TASK_RETRY_SCHEDULED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=record.state.requested_agent or record.state.agent,
                payload={
                    "retry_count": record.state.retry_count,
                    "max_retries": record.state.max_retries,
                    "next_retry_at": record.state.next_retry_at,
                    "error_type": error_type,
                },
            )
        )
        return True

    def activate_retry(self, project_name: str, task_id: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        record = TaskStore(project).activate_retry(task_id)
        self._dispatcher(project).emit(
            Event(
                TASK_RETRIED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=record.state.requested_agent or record.state.agent,
                payload={"retry_count": record.state.retry_count, "manual": False},
            )
        )
        return record

    def recover_orphan(self, project_name: str, task_id: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks = TaskStore(project)
        before = tasks.get_task(task_id).state
        dispatcher = self._dispatcher(project)
        dispatcher.emit(
            Event(
                TASK_ORPHANED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=before.agent,
                payload={"run_id": before.active_run_id},
            )
        )
        record = tasks.recover_orphan(
            task_id,
            policy=self.orphan_policy,
            max_retries=self.max_retries,
            retry_delay_seconds=self.retry_delay_seconds,
        )
        dispatcher.emit(
            Event(
                TASK_RECOVERED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=record.state.agent,
                payload={
                    "resolution": record.state.status.value,
                    "orphan_policy": self.orphan_policy,
                    "retry_count": record.state.retry_count,
                },
            )
        )
        return record

    def _dispatcher(self, project: ProjectStore) -> EventDispatcher:
        dispatcher = EventDispatcher()
        AuditLogger(project.log_path, project.project_name).subscribe(
            dispatcher, ALL_EVENTS
        )
        self.script_registry.subscribe_all(
            dispatcher,
            self.script_runner,
            project_path=project.project_path,
            repository_path=self.repository_root,
        )
        if self.vcs is not None:
            def snapshot(event: Event):
                result = self.vcs.commit(
                    f"ai({event.agent}): {event.task_id} coordination snapshot",
                    project.coordination_snapshot_paths(),
                )
                if not result.success:
                    raise RuntimeError(result.stderr or result.error_type or "VCS failed")
                return result

            dispatcher.subscribe(
                HANDOFF_CREATED,
                snapshot,
                critical=False,
                name="vcs:coordination-snapshot",
            )
        return dispatcher
