"""Restart-safe task supervision built on durable project-local state."""

import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from virtuoso.process import ProcessControl
from virtuoso.storage.locking import FileLock, LockTimeoutError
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
    ) -> None:
        self.coordination = coordination
        self.poll_interval_seconds = poll_interval_seconds
        self.stale_lock_seconds = stale_lock_seconds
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
                self.coordination.execute_task(
                    project.project_name,
                    current.state.id,
                    current.state.agent,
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


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()
