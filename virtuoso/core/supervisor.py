"""Restart-safe task supervision built on durable project-local state."""

import logging
import json
import os
import signal
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional

from virtuoso.process import ProcessControl
from virtuoso.storage.locking import FileLock, LockTimeoutError, process_is_alive
from virtuoso.storage.project_store import ProjectStore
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
    ) -> None:
        self.heartbeat_seconds = heartbeat_seconds
        self.cancel_grace_seconds = cancel_grace_seconds

    def begin_attempt(
        self, task_store: TaskStore, task_id: str, agent: str
    ) -> TrackedAttempt:
        task, run = task_store.begin_run(
            task_id, agent, owner_pid=os.getpid()
        )
        run_id = run.state.run_id

        def process_started(pid: int) -> None:
            task_store.update_run(
                task_id,
                run_id,
                pid=pid,
                status=RunStatus.RUNNING,
                heartbeat_at=_utc_now(),
            )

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
    ) -> Optional[TaskStatus]:
        _, _, resolved = task_store.finish_run(
            task_id,
            tracked.run_id,
            result,
            task_status=task_status,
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
    ) -> None:
        self.coordination = coordination
        self.poll_interval_seconds = poll_interval_seconds
        self.stale_lock_seconds = stale_lock_seconds
        self.orphan_after_seconds = orphan_after_seconds
        self.lock_path = coordination.projects_root / ".virtuoso-supervisor.lock"
        self._lock: Optional[FileLock] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self.last_error: Optional[BaseException] = None

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        if self.is_running:
            return
        lock = FileLock(
            self.lock_path,
            owner="task-supervisor",
            timeout_seconds=0.0,
            stale_after_seconds=self.stale_lock_seconds,
        )
        try:
            lock.acquire()
        except LockTimeoutError as error:
            raise SupervisorAlreadyRunning(
                f"A supervisor already owns {self.coordination.projects_root}"
            ) from error
        self._lock = lock
        self._stop_event.clear()
        self.last_error = None
        self._thread = threading.Thread(
            target=self._run_loop,
            name="virtuoso-task-supervisor",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout_seconds: float = 10.0) -> bool:
        self._stop_event.set()
        thread = self._thread
        if thread:
            thread.join(timeout=max(0.0, timeout_seconds))
        return not bool(thread and thread.is_alive())

    def run_once(self) -> int:
        executed = 0
        for project_path in self._project_paths():
            project = ProjectStore.from_name(
                self.coordination.projects_root, project_path.name
            )
            tasks = TaskStore(project)
            for record in list(tasks.iter_tasks()):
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
            queued = [
                record
                for record in tasks.iter_tasks()
                if record.state.status == TaskStatus.QUEUED
            ]
            for record in queued:
                if self._stop_event.is_set():
                    return executed
                current = tasks.get_task(record.state.id)
                if current.state.status != TaskStatus.QUEUED:
                    continue
                outcome = self.coordination.execute_task(
                    project.project_name,
                    current.state.id,
                    current.state.requested_agent or current.state.agent,
                )
                if not outcome.success:
                    self.coordination.schedule_automatic_retry(
                        project.project_name,
                        current.state.id,
                        outcome.result.error_type,
                    )
                executed += 1
        return executed

    def _run_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    self.run_once()
                except Exception as error:
                    self.last_error = error
                    LOGGER.exception("Task supervisor iteration failed")
                self._stop_event.wait(self.poll_interval_seconds)
        finally:
            if self._lock is not None:
                try:
                    self._lock.release()
                except Exception:
                    LOGGER.exception("Could not release supervisor lock")
                self._lock = None

    def _project_paths(self):
        return sorted(
            path
            for path in self.coordination.projects_root.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        )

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

        if run and process_is_alive(run.state.pid):
            return False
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
        if process_is_alive(pid):
            if self._project_lock_has_live_owner(project):
                return False
            if not self._terminate_external_process(pid):
                return False
        self.coordination.complete_cancel(project.project_name, task_id)
        return True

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
