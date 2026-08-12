"""Durable project task-workspace metadata."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from virtuoso.core.models import WorkspaceState, WorkspaceStatus

from .filesystem import atomic_create_json, atomic_write_json
from .locking import FileLock
from .project_store import ProjectBoundaryError, ProjectStore


WORKSPACE_ID_PATTERN = re.compile(r"^workspace_[a-f0-9]{32}$")
SAFE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


@dataclass(frozen=True)
class WorkspaceIssue:
    project: str
    path: Path
    record_type: str
    error: str


class WorkspaceStore:
    def __init__(self, project: ProjectStore) -> None:
        self.project = project

    def create(self, state: WorkspaceState) -> WorkspaceState:
        if state.project != self.project.project_name:
            raise ValueError("Workspace project identity mismatch")
        path = self._record_path(state.task_id, state.workspace_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not atomic_create_json(path, state.to_dict()):
            raise FileExistsError(
                f"Workspace already exists: {state.task_id}/{state.workspace_id}"
            )
        return state

    def get(self, task_id: str, workspace_id: str) -> WorkspaceState:
        path = self._record_path(task_id, workspace_id)
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ValueError(f"Workspace record must be an object: {path}")
        state = WorkspaceState.from_dict(payload)
        if state.schema_version != 1:
            raise ValueError(f"Unsupported workspace schema: {state.schema_version}")
        if state.task_id != task_id or state.workspace_id != workspace_id:
            raise ValueError(f"Workspace identity mismatch: {path}")
        return state

    def update(self, task_id: str, workspace_id: str, **changes) -> WorkspaceState:
        with self._lock(task_id, workspace_id, "update"):
            state = self.get(task_id, workspace_id)
            for key, value in changes.items():
                if not hasattr(state, key):
                    raise ValueError(f"Unknown workspace field: {key}")
                if key == "status" and not isinstance(value, WorkspaceStatus):
                    value = WorkspaceStatus(value)
                setattr(state, key, value)
            atomic_write_json(
                self._record_path(task_id, workspace_id), state.to_dict()
            )
            return state

    def scan(
        self, task_id: Optional[str] = None
    ) -> Tuple[List[WorkspaceState], List[WorkspaceIssue]]:
        records: List[WorkspaceState] = []
        issues: List[WorkspaceIssue] = []
        roots = []
        if task_id is not None:
            self._validate_id(task_id, "task")
            roots = [self.project.tasks_dir / task_id / "workspaces"]
        else:
            roots = sorted(self.project.tasks_dir.glob("*/workspaces"))
        for root in roots:
            if not root.is_dir():
                continue
            selected_task = root.parent.name
            for path in sorted(root.glob("workspace_*.json")):
                try:
                    records.append(self.get(selected_task, path.stem))
                except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                    issues.append(
                        WorkspaceIssue(
                            self.project.project_name,
                            path,
                            "workspace_state",
                            str(error) or error.__class__.__name__,
                        )
                    )
        return records, issues

    def _record_path(self, task_id: str, workspace_id: str) -> Path:
        self._validate_id(task_id, "task")
        if not WORKSPACE_ID_PATTERN.fullmatch(workspace_id):
            raise ProjectBoundaryError(f"Invalid workspace id: {workspace_id!r}")
        root = (self.project.tasks_dir / task_id / "workspaces").resolve()
        path = (root / f"{workspace_id}.json").resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise ProjectBoundaryError("Workspace metadata path escapes task") from error
        return path

    @staticmethod
    def _validate_id(value: str, label: str) -> None:
        if not SAFE_ID_PATTERN.fullmatch(value):
            raise ProjectBoundaryError(f"Invalid {label} id: {value!r}")

    def _lock(self, task_id: str, workspace_id: str, action: str) -> FileLock:
        path = self._record_path(task_id, workspace_id)
        return FileLock(
            self.project.ai_dir
            / "locks"
            / f"workspace-{path.stem}.lock",
            owner=f"workspace:{action}",
            timeout_seconds=5,
            stale_after_seconds=300,
        )
