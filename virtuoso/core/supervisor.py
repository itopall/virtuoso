"""Restart-safe task supervision built on durable project-local state."""

import logging
import json
import os
import signal
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Optional

from virtuoso.process import ProcessControl
from virtuoso.storage.lease import LeaseOwnershipError, SupervisorLease
from virtuoso.storage.locking import process_is_alive
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.process_identity import (
    ProcessMatch,
    compare_process_identity,
    get_process_identity,
)
from virtuoso.storage.runtime import RuntimeStore
from virtuoso.storage.task_store import TaskStore

from .models import ExecutionResult, RunStatus, TaskStatus

if TYPE_CHECKING:
    from .task_service import CoordinationService


LOGGER = logging.getLogger(__name__)


class SupervisorAlreadyRunning(RuntimeError):
    pass


@dataclass(frozen=True)
class TrackedAttempt:
    attempt: int
    run_id: str
    control: ProcessControl


class DurableRunTracker:
    """Bridge agent attempts to atomic run records and cancellation state."""

    def __init__(
        self,
        *,
        heartbeat_seconds: float = 30.0,
        cancel_grace_seconds: float = 5.0,
        supervisor_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        workspace_path: Optional[str] = None,
        workspace_branch: Optional[str] = None,
        workspace_base_revision: Optional[str] = None,
        on_run_started: Optional[Callable[[str], None]] = None,
        on_process_started: Optional[Callable[[str, int], None]] = None,
        is_shutdown_requested: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.heartbeat_seconds = heartbeat_seconds
        self.cancel_grace_seconds = cancel_grace_seconds
        self.supervisor_id = supervisor_id
        self.workspace_id = workspace_id
        self.workspace_path = workspace_path
        self.workspace_branch = workspace_branch
        self.workspace_base_revision = workspace_base_revision
        self.on_run_started = on_run_started
        self.on_process_started = on_process_started
        self.is_shutdown_requested = is_shutdown_requested
        owner_identity = get_process_identity(os.getpid())
        self.owner_process_start_identity = (
            owner_identity.start_token if owner_identity else None
        )

    def begin_attempt(
        self, task_store: TaskStore, task_id: str, agent: str
    ) -> TrackedAttempt:
        task, run = task_store.begin_run(
            task_id,
            agent,
            owner_pid=os.getpid(),
            owner_supervisor_id=self.supervisor_id,
            owner_process_start_identity=self.owner_process_start_identity,
            workspace_id=self.workspace_id,
            workspace_path=self.workspace_path,
            workspace_branch=self.workspace_branch,
            workspace_base_revision=self.workspace_base_revision,
        )
        run_id = run.state.run_id
        if self.on_run_started:
            self.on_run_started(run_id)

        def process_started(pid: int) -> None:
            identity = get_process_identity(pid)
            task_store.update_run(
                task_id,
                run_id,
                pid=pid,
                process_start_identity=(identity.start_token if identity else None),
                status=RunStatus.RUNNING,
                heartbeat_at=_utc_now(),
            )
            if self.on_process_started:
                self.on_process_started(run_id, pid)

        def heartbeat() -> None:
            task_store.update_run(task_id, run_id, heartbeat_at=_utc_now())

        def cancel_requested() -> bool:
            return (
                task_store.get_task(task_id).state.status
                == TaskStatus.CANCEL_REQUESTED
            )

        return TrackedAttempt(
            attempt=task.state.attempt,
            run_id=run_id,
            control=ProcessControl(
                on_started=process_started,
                on_heartbeat=heartbeat,
                is_cancel_requested=cancel_requested,
                is_shutdown_requested=self.is_shutdown_requested,
                heartbeat_seconds=self.heartbeat_seconds,
                cancel_grace_seconds=self.cancel_grace_seconds,
            ),
        )

    def finish_attempt(
        self,
        task_store: TaskStore,
        task_id: str,
        tracked: TrackedAttempt,
        result: ExecutionResult,
        *,
        task_status: Optional[TaskStatus],
        terminal_event_id: Optional[str] = None,
        critical_handlers_completed: bool = False,
    ) -> Optional[TaskStatus]:
        _, _, resolved = task_store.finish_run(
            task_id,
            tracked.run_id,
            result,
            task_status=task_status,
            terminal_event_id=terminal_event_id,
            critical_handlers_completed=critical_handlers_completed,
        )
        return resolved


class TaskSupervisor:
    """Single-owner polling worker; durable filesystem state is authoritative."""

    def __init__(
        self,
        coordination: "CoordinationService",
        *,
        poll_interval_seconds: float = 1.0,
        stale_lock_seconds: float = 120.0,
        orphan_after_seconds: float = 120.0,
        lease_heartbeat_seconds: float = 5.0,
        lease_timeout_seconds: float = 30.0,
        standby_poll_seconds: float = 2.0,
        drain_seconds: float = 30.0,
        max_parallel_tasks: int = 1,
        owner_id: Optional[str] = None,
    ) -> None:
        self.coordination = coordination
        self.poll_interval_seconds = poll_interval_seconds
        self.stale_lock_seconds = stale_lock_seconds
        self.orphan_after_seconds = orphan_after_seconds
        self.lease_heartbeat_seconds = lease_heartbeat_seconds
        self.lease_timeout_seconds = lease_timeout_seconds
        self.standby_poll_seconds = standby_poll_seconds
        self.drain_seconds = drain_seconds
        if max_parallel_tasks <= 0:
            raise ValueError("Maximum parallel tasks must be positive")
        self.max_parallel_tasks = max_parallel_tasks
        self.owner_id = owner_id or f"supervisor_{uuid.uuid4().hex}"
        self.runtime = RuntimeStore(coordination.projects_root)
        self.lease = SupervisorLease(
            self.runtime.lease_path,
            owner_id=self.owner_id,
            timeout_seconds=self.lease_timeout_seconds,
        )
        self._thread: Optional[threading.Thread] = None
        self._renew_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._renew_stop = threading.Event()
        self._lease_lost = threading.Event()
        self.last_error: Optional[BaseException] = None
        self.state = "stopped"
        self.active_task_id: Optional[str] = None
        self.active_run_id: Optional[str] = None
        self._active_lock = threading.Lock()
        self._active_runs: dict[str, Optional[str]] = {}

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._renew_stop.clear()
        self._lease_lost.clear()
        self.last_error = None
        self.state = "starting"
        self._thread = threading.Thread(
            target=self._run_loop,
            name="virtuoso-task-supervisor",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout_seconds: Optional[float] = None) -> bool:
        # Claiming must stop before any runtime/audit I/O can block.
        self._stop_event.set()
        if self.lease.owned:
            try:
                self._set_state("draining", event="supervisor.draining")
            except OSError as error:
                self.last_error = error
                self.state = "draining"
                LOGGER.exception("Could not persist supervisor draining state")
        thread = self._thread
        if thread:
            wait_seconds = self.drain_seconds if timeout_seconds is None else timeout_seconds
            thread.join(timeout=max(0.0, wait_seconds))
        stopped = not bool(thread and thread.is_alive())
        if not stopped:
            self.last_error = TimeoutError("Supervisor drain timed out")
            self._set_state("degraded", event="supervisor.degraded")
        return stopped

    def run_once(self) -> int:
        self.coordination.reconcile_events(limit=50)
        self.coordination.reconcile_delegations()
        self.coordination.reconcile_plans()
        candidates = []
        selected_projects = set()
        for project_path in self._project_paths():
            project = ProjectStore.from_name(
                self.coordination.projects_root, project_path.name
            )
            tasks = TaskStore(project)
            records, issues = tasks.scan_tasks()
            self.coordination.record_storage_issues(issues)
            for record in records:
                if record.state.status == TaskStatus.RUNNING:
                    self._recover_if_orphaned(project, tasks, record.state.id)
                elif record.state.status == TaskStatus.CANCEL_REQUESTED:
                    self._recover_cancel_requested(project, tasks, record.state.id)
                elif (
                    record.state.status == TaskStatus.RETRY_WAIT
                    and self._retry_is_due(record.state.next_retry_at)
                ):
                    self.coordination.activate_retry(
                        project.project_name, record.state.id
                    )
            records, issues = tasks.scan_tasks()
            self.coordination.record_storage_issues(issues)
            queued = [
                record
                for record in records
                if record.state.status == TaskStatus.QUEUED
            ]
            group_order = {}
            for index, record in enumerate(queued):
                group = record.state.plan_version_id or f"task:{record.state.id}"
                group_order.setdefault(group, index)
            queued = sorted(
                queued,
                key=lambda record: (
                    group_order[record.state.plan_version_id or f"task:{record.state.id}"],
                    *self.coordination.plan_service.scheduling_key(
                        project.project_name, record.state,
                    ),
                ),
            )
            for record in queued:
                if self._stop_event.is_set():
                    break
                current = tasks.get_task(record.state.id)
                if current.state.status != TaskStatus.QUEUED:
                    continue
                if (
                    self.coordination.workspace_mode == "shared"
                    and project.project_name in selected_projects
                ):
                    continue
                candidates.append((project.project_name, current))
                selected_projects.add(project.project_name)
                if len(candidates) >= self.max_parallel_tasks:
                    break
            if len(candidates) >= self.max_parallel_tasks or self._stop_event.is_set():
                break
        if not candidates:
            return 0
        if len(candidates) == 1:
            project_name, record = candidates[0]
            self._execute_candidate(project_name, record)
            return 1
        executed = 0
        with ThreadPoolExecutor(
            max_workers=self.max_parallel_tasks,
            thread_name_prefix="virtuoso-task",
        ) as pool:
            futures = {
                pool.submit(self._execute_candidate, project_name, record): (
                    project_name,
                    record.state.id,
                )
                for project_name, record in candidates
            }
            for future in as_completed(futures):
                project_name, task_id = futures[future]
                try:
                    future.result()
                except Exception:
                    LOGGER.exception(
                        "Parallel task worker failed for %s/%s",
                        project_name,
                        task_id,
                    )
                executed += 1
        return executed

    def _execute_candidate(self, project_name: str, record) -> None:
        task_id = record.state.id
        self._activate_task(task_id)
        try:
            outcome = self.coordination.execute_task(
                project_name,
                task_id,
                supervisor_id=self.owner_id,
                on_run_started=lambda run_id: self._on_run_started(
                    task_id, run_id
                ),
                on_process_started=lambda run_id, pid: self._on_process_started(
                    task_id, run_id, pid
                ),
                is_shutdown_requested=self._stop_event.is_set,
            )
            if not outcome.success:
                self.coordination.schedule_automatic_retry(
                    project_name, task_id, outcome.result.error_type
                )
        finally:
            self._deactivate_task(task_id)

    def _run_loop(self) -> None:
        self.runtime.append_event("supervisor.started", owner_id=self.owner_id)
        try:
            while not self._stop_event.is_set():
                if not self.lease.owned:
                    acquired = self.lease.try_acquire()
                    if not acquired.acquired:
                        if self.state != "standby":
                            self._set_state(
                                "standby",
                                event="supervisor.standby",
                                write_health=False,
                            )
                        self._stop_event.wait(self.standby_poll_seconds)
                        continue
                    self._lease_lost.clear()
                    self._start_lease_renewal()
                    self._set_state(
                        "active",
                        event=(
                            "supervisor.takeover"
                            if acquired.takeover
                            else "supervisor.active"
                        ),
                    )
                if self._lease_lost.is_set():
                    self._stop_lease_renewal()
                    self._set_state(
                        "degraded", event="supervisor.degraded", write_health=False
                    )
                    self._stop_event.wait(self.standby_poll_seconds)
                    continue
                try:
                    self.run_once()
                except Exception as error:
                    self.last_error = error
                    LOGGER.exception("Task supervisor iteration failed")
                self._stop_event.wait(self.poll_interval_seconds)
        finally:
            self._stop_lease_renewal()
            if self.lease.owned:
                try:
                    self.lease.release()
                except Exception:
                    LOGGER.exception("Could not release supervisor lease")
            self._set_state("stopped", event="supervisor.stopped")

    def _start_lease_renewal(self) -> None:
        self._renew_stop.clear()
        self._renew_thread = threading.Thread(
            target=self._renew_lease_loop,
            name=f"virtuoso-lease-{self.owner_id}",
            daemon=True,
        )
        self._renew_thread.start()

    def _stop_lease_renewal(self) -> None:
        self._renew_stop.set()
        thread = self._renew_thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=max(1.0, self.lease_heartbeat_seconds * 2))
        self._renew_thread = None

    def _renew_lease_loop(self) -> None:
        while not self._renew_stop.wait(self.lease_heartbeat_seconds):
            try:
                self.lease.renew()
                self._write_health()
            except (LeaseOwnershipError, OSError, ValueError) as error:
                self.last_error = error
                self.lease.mark_lost()
                self._lease_lost.set()
                LOGGER.exception("Supervisor lease renewal failed")
                return

    def _set_state(
        self,
        state: str,
        *,
        event: Optional[str] = None,
        write_health: bool = True,
    ) -> None:
        self.state = state
        if write_health:
            self._write_health()
        if event:
            self.runtime.append_event(
                event,
                owner_id=self.owner_id,
                payload={"state": state},
            )

    def _write_health(self) -> None:
        lease = self.lease.inspect()
        if lease is not None and lease.owner_id != self.owner_id:
            return
        with self._active_lock:
            active_task_ids = sorted(self._active_runs)
            active_run_ids = sorted(
                run_id for run_id in self._active_runs.values() if run_id
            )
            active_task_id = active_task_ids[0] if active_task_ids else None
            active_run_id = active_run_ids[0] if active_run_ids else None
            self.active_task_id = active_task_id
            self.active_run_id = active_run_id
        self.runtime.write_health(
            {
                "state": self.state,
                "owner_id": self.owner_id,
                "pid": os.getpid(),
                "started_at": lease.started_at if lease else None,
                "heartbeat_at": lease.heartbeat_at if lease else _utc_now(),
                "lease_expires_at": lease.lease_expires_at if lease else None,
                "active_task_id": active_task_id,
                "active_run_id": active_run_id,
                "active_task_ids": active_task_ids,
                "active_run_ids": active_run_ids,
                "active_task_count": len(active_task_ids),
                "max_parallel_tasks": self.max_parallel_tasks,
                "last_error": str(self.last_error) if self.last_error else None,
            }
        )

    def _project_paths(self):
        return sorted(
            path
            for path in self.coordination.projects_root.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        )

    def _activate_task(self, task_id: str) -> None:
        with self._active_lock:
            self._active_runs[task_id] = None
        self._write_health()

    def _deactivate_task(self, task_id: str) -> None:
        with self._active_lock:
            self._active_runs.pop(task_id, None)
        self._write_health()

    def _on_run_started(self, task_id: str, run_id: str) -> None:
        with self._active_lock:
            if task_id in self._active_runs:
                self._active_runs[task_id] = run_id
        self._write_health()

    def _on_process_started(self, task_id: str, run_id: str, pid: int) -> None:
        with self._active_lock:
            matches = self._active_runs.get(task_id) == run_id
        if matches:
            self._write_health()

    def _recover_if_orphaned(
        self, project: ProjectStore, tasks: TaskStore, task_id: str
    ) -> bool:
        task = tasks.get_task(task_id)
        run = None
        if task.state.active_run_id:
            try:
                run = tasks.get_run(task_id, task.state.active_run_id)
            except (FileNotFoundError, ValueError):
                run = None

        process_match = self._run_process_match(run.state) if run else ProcessMatch.DEAD
        workspace_valid = (
            self.coordination.validate_run_workspace(project, run.state)
            if run
            else True
        )
        if run and process_match in {
            ProcessMatch.SAME,
            ProcessMatch.UNKNOWN,
        }:
            return False
        if not workspace_valid:
            self.coordination.recover_orphan(project.project_name, task_id)
            return True
        if self._project_lock_has_live_owner(project):
            return False

        heartbeat = (
            run.state.heartbeat_at
            if run
            else task.state.updated_at or task.state.started_at
        )
        if not self._is_stale(heartbeat, task.state_path):
            return False
        self.coordination.recover_orphan(project.project_name, task_id)
        return True

    def _recover_cancel_requested(
        self, project: ProjectStore, tasks: TaskStore, task_id: str
    ) -> bool:
        task = tasks.get_task(task_id)
        run = None
        if task.state.active_run_id:
            try:
                run = tasks.get_run(task_id, task.state.active_run_id)
            except (FileNotFoundError, ValueError):
                run = None
        pid = run.state.pid if run else None
        process_match = self._run_process_match(run.state) if run else ProcessMatch.DEAD
        if process_match in {ProcessMatch.SAME, ProcessMatch.UNKNOWN}:
            if self._project_lock_has_live_owner(project):
                return False
            if not self._terminate_external_process(pid):
                return False
        self.coordination.complete_cancel(project.project_name, task_id)
        return True

    @staticmethod
    def _run_process_match(run_state) -> ProcessMatch:
        match = compare_process_identity(
            run_state.pid, run_state.process_start_identity
        )
        if match == ProcessMatch.UNKNOWN and process_is_alive(run_state.pid):
            LOGGER.warning(
                "Process start identity unavailable for run %s; using conservative "
                "PID-liveness fallback",
                run_state.run_id,
            )
        return match

    def _terminate_external_process(self, pid: Optional[int]) -> bool:
        if not isinstance(pid, int) or pid <= 0:
            return True
        if os.name != "posix":
            LOGGER.error(
                "Restart-time cancellation of PID %s is unsupported on %s",
                pid,
                os.name,
            )
            return False
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        except (PermissionError, OSError):
            LOGGER.exception("Could not terminate recovered process %s", pid)
            return False
        deadline = time.monotonic() + self.coordination.cancel_grace_seconds
        while process_is_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        if process_is_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                return True
            except (PermissionError, OSError):
                LOGGER.exception("Could not kill recovered process %s", pid)
                return False
            deadline = time.monotonic() + 1.0
            while process_is_alive(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
        return not process_is_alive(pid)

    def _project_lock_has_live_owner(self, project: ProjectStore) -> bool:
        path = project.ai_dir / "locks" / "project.lock"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return False
        return process_is_alive(payload.get("pid"))

    def _is_stale(self, timestamp: Optional[str], fallback_path: Path) -> bool:
        try:
            observed = datetime.fromisoformat(timestamp or "")
            if observed.tzinfo is None:
                observed = observed.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - observed).total_seconds()
        except ValueError:
            try:
                age = datetime.now(timezone.utc).timestamp() - fallback_path.stat().st_mtime
            except OSError:
                return False
        return age > self.orphan_after_seconds

    @staticmethod
    def _retry_is_due(timestamp: Optional[str]) -> bool:
        if not timestamp:
            return True
        try:
            due = datetime.fromisoformat(timestamp)
            if due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
        except ValueError:
            return False
        return datetime.now(timezone.utc) >= due


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()
