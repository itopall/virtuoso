"""Vendor-neutral task workspace boundary."""

from abc import ABC, abstractmethod
from pathlib import Path
from typing import List, Optional

from virtuoso.storage.project_store import ProjectStore

from .models import SnapshotResult, WorkspaceDiff, WorkspaceState
from virtuoso.vcs.base import CleanupInspection, CleanupRemoval


class WorkspaceError(RuntimeError):
    def __init__(self, message: str, *, error_type: str) -> None:
        super().__init__(message)
        self.error_type = error_type


class TaskWorkspaceManager(ABC):
    @abstractmethod
    def create_workspace(
        self,
        project: ProjectStore,
        task_id: str,
        attempt: int,
        *,
        owner_supervisor_id: Optional[str] = None,
        dependency_snapshots=(),
        composition_order=(),
        carried_snapshot=None,
    ) -> WorkspaceState:
        raise NotImplementedError

    @abstractmethod
    def validate_workspace(
        self, project: ProjectStore, workspace: WorkspaceState
    ) -> WorkspaceState:
        raise NotImplementedError

    @abstractmethod
    def mark_in_use(
        self,
        project: ProjectStore,
        task_id: str,
        workspace_id: str,
        run_id: str,
    ) -> WorkspaceState:
        raise NotImplementedError

    @abstractmethod
    def complete_workspace(
        self, project: ProjectStore, task_id: str, workspace_id: str
    ) -> WorkspaceState:
        raise NotImplementedError

    @abstractmethod
    def list_workspaces(
        self, project: ProjectStore, task_id: Optional[str] = None
    ) -> List[WorkspaceState]:
        raise NotImplementedError

    @abstractmethod
    def fingerprint_workspace(
        self, project: ProjectStore, workspace: WorkspaceState
    ) -> str:
        raise NotImplementedError

    @abstractmethod
    def workspace_path(self, workspace: WorkspaceState) -> Path:
        raise NotImplementedError

    @abstractmethod
    def workspace_is_clean(
        self, project: ProjectStore, workspace: WorkspaceState
    ) -> bool:
        raise NotImplementedError

    @abstractmethod
    def inspect_diff(
        self, project: ProjectStore, workspace: WorkspaceState, max_bytes: int
    ) -> WorkspaceDiff:
        raise NotImplementedError

    @abstractmethod
    def inspect_snapshot_diff(
        self, project: ProjectStore, workspace: WorkspaceState, max_bytes: int
    ) -> WorkspaceDiff:
        raise NotImplementedError

    @abstractmethod
    def snapshot_workspace(
        self, project: ProjectStore, workspace: WorkspaceState
    ) -> SnapshotResult:
        raise NotImplementedError

    @abstractmethod
    def inspect_for_cleanup(
        self, project: ProjectStore, workspace: WorkspaceState
    ) -> CleanupInspection:
        raise NotImplementedError

    @abstractmethod
    def remove_worktree(
        self,
        project: ProjectStore,
        workspace: WorkspaceState,
        expected_fingerprint: str,
        plan_id: str,
    ) -> CleanupRemoval:
        raise NotImplementedError
