"""Durable task documents and validated state transitions."""

import os
import re
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from virtuoso.core.models import TaskState, TaskStatus

from .filesystem import (
    atomic_create_json,
    atomic_write_json,
    atomic_write_text,
    sync_directory,
)
from .project_store import ProjectBoundaryError, ProjectStore


TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
TERMINAL_STATUSES = {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.BLOCKED}
ALLOWED_TRANSITIONS = {
    TaskStatus.QUEUED: {TaskStatus.RUNNING, TaskStatus.BLOCKED},
    TaskStatus.RUNNING: TERMINAL_STATUSES,
    TaskStatus.SUCCEEDED: set(),
    TaskStatus.FAILED: set(),
    TaskStatus.BLOCKED: set(),
}


class TaskNotFoundError(FileNotFoundError):
    pass


class InvalidTaskTransition(ValueError):
    pass


@dataclass(frozen=True)
class TaskRecord:
    state: TaskState
    task_path: Path
    state_path: Path


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TaskStore:
    def __init__(self, project: ProjectStore) -> None:
        self.project = project

    def _validate_task_id(self, task_id: str) -> str:
        if not TASK_ID_PATTERN.fullmatch(task_id):
            raise ProjectBoundaryError(f"Invalid task id: {task_id!r}")
        return task_id

    @staticmethod
    def generate_task_id() -> str:
        return f"task_{uuid.uuid4().hex}"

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
    ) -> TaskRecord:
        identifier = self._validate_task_id(task_id or self.generate_task_id())
        task_dir = self._task_directory(identifier)
        if task_dir.exists():
            raise FileExistsError(f"Task already exists: {identifier}")
        state = TaskState(
            id=identifier,
            project=self.project.project_name,
            status=TaskStatus.QUEUED,
            agent=agent,
            attempt=0,
            created_at=_utc_now(),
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
        import json

        with state_path.open("r", encoding="utf-8") as handle:
            state = TaskState.from_dict(json.load(handle))
        return TaskRecord(state, task_path, state_path)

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

    def begin_attempt(self, task_id: str, agent: str) -> TaskRecord:
        record = self.get_task(task_id)
        state = record.state
        if state.status not in {TaskStatus.QUEUED, TaskStatus.RUNNING}:
            raise InvalidTaskTransition(
                f"Cannot start attempt from terminal status {state.status.value}"
            )
        state.status = TaskStatus.RUNNING
        state.agent = agent
        state.attempt += 1
        state.started_at = state.started_at or _utc_now()
        state.error = None
        atomic_write_json(record.state_path, state.to_dict())
        return TaskRecord(state, record.task_path, record.state_path)

    def update_state(
        self,
        task_id: str,
        status: TaskStatus,
        result: Optional[str] = None,
        error: Optional[str] = None,
    ) -> TaskRecord:
        record = self.get_task(task_id)
        state = record.state
        if status not in ALLOWED_TRANSITIONS[state.status]:
            raise InvalidTaskTransition(
                f"Invalid transition: {state.status.value} -> {status.value}"
            )
        state.status = status
        state.result = result
        state.error = error
        if status in TERMINAL_STATUSES:
            state.completed_at = _utc_now()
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
