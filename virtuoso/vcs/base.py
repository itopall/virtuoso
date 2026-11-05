"""Vendor-neutral VCS boundary."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from virtuoso.core.models import IntegrationWorkspaceState


@dataclass(frozen=True)
class VCSResult:
    success: bool
    changed: bool = False
    commit_hash: Optional[str] = None
    stdout: str = ""
    stderr: str = ""
    error_type: Optional[str] = None


@dataclass(frozen=True)
class PublishTarget:
    branch: str
    head: str


@dataclass(frozen=True)
class IntegrationPreparation:
    success: bool
    workspace: Optional[IntegrationWorkspaceState] = None
    reason: Optional[str] = None
    fingerprint: Optional[str] = None
    diff_summary: Optional[Dict[str, object]] = None


@dataclass(frozen=True)
class PublishMergeResult:
    success: bool
    reason: Optional[str] = None
    merge_commit: Optional[str] = None
    target_head_before: Optional[str] = None
    target_head_after: Optional[str] = None


@dataclass(frozen=True)
class PublishReconciliation:
    outcome: str
    merge_commit: Optional[str] = None
    target_head: Optional[str] = None


@dataclass(frozen=True)
class PlanCompositionSource:
    node_id: str
    snapshot_commit: str
    base_revision: str
    allow_noop: bool = False


@dataclass(frozen=True)
class PlanCompositionResult:
    success: bool
    workspace: Optional[IntegrationWorkspaceState] = None
    integration_commit: Optional[str] = None
    fingerprint: Optional[str] = None
    diff_summary: Optional[Dict[str, object]] = None
    reason: Optional[str] = None


@dataclass(frozen=True)
class CleanupInspection:
    valid: bool
    exists: bool
    clean: bool
    fingerprint: Optional[str] = None
    head: Optional[str] = None
    branch: Optional[str] = None
    estimated_bytes: int = 0
    reason: Optional[str] = None


@dataclass(frozen=True)
class CleanupRemoval:
    success: bool
    removed: bool
    reclaimed_bytes: int = 0
    reason: Optional[str] = None


class PublishVCS(ABC):
    @abstractmethod
    def resolve_target(
        self,
        repository: Path,
        requested_branch: Optional[str],
        allowed_branches: Sequence[str],
    ) -> PublishTarget:
        raise NotImplementedError

    @abstractmethod
    def verify_snapshot(
        self, repository: Path, source_branch: str, snapshot_commit: str
    ) -> bool:
        raise NotImplementedError

    @abstractmethod
    def canonical_is_clean(self, repository: Path) -> bool:
        raise NotImplementedError

    @abstractmethod
    def prepare_integration_workspace(
        self,
        repository: Path,
        integration_root: Path,
        publish_id: str,
        target: PublishTarget,
        source_commit: str,
    ) -> IntegrationPreparation:
        raise NotImplementedError

    @abstractmethod
    def compose_plan_integration(
        self,
        repository: Path,
        integration_root: Path,
        integration_id: str,
        target: PublishTarget,
        sources: Sequence[PlanCompositionSource],
    ) -> PlanCompositionResult:
        raise NotImplementedError

    @abstractmethod
    def prepare_commit_integration_workspace(
        self,
        repository: Path,
        integration_root: Path,
        publish_id: str,
        target: PublishTarget,
        source_commit: str,
    ) -> IntegrationPreparation:
        raise NotImplementedError

    @abstractmethod
    def committed_integration_fingerprint(
        self, workspace: IntegrationWorkspaceState
    ) -> str:
        raise NotImplementedError

    @abstractmethod
    def snapshot_diff_summary(
        self,
        repository: Path,
        base_revision: str,
        snapshot_commit: str,
        *,
        allow_noop: bool = False,
    ) -> Dict[str, object]:
        raise NotImplementedError

    @abstractmethod
    def integration_path(self, workspace: IntegrationWorkspaceState) -> Path:
        raise NotImplementedError

    @abstractmethod
    def integration_fingerprint(
        self, workspace: IntegrationWorkspaceState
    ) -> str:
        raise NotImplementedError

    @abstractmethod
    def merge_snapshot(
        self,
        repository: Path,
        workspace: IntegrationWorkspaceState,
        expected_fingerprint: str,
        publish_id: str,
        operator: str,
    ) -> PublishMergeResult:
        raise NotImplementedError

    @abstractmethod
    def reconcile_merge(
        self,
        repository: Path,
        workspace: IntegrationWorkspaceState,
        publish_id: str,
    ) -> PublishReconciliation:
        raise NotImplementedError

    @abstractmethod
    def inspect_integration_for_cleanup(
        self, repository: Path, workspace: IntegrationWorkspaceState
    ) -> CleanupInspection:
        raise NotImplementedError

    @abstractmethod
    def remove_integration_worktree(
        self,
        repository: Path,
        workspace: IntegrationWorkspaceState,
        expected_fingerprint: str,
        plan_id: str,
    ) -> CleanupRemoval:
        raise NotImplementedError


class VCSAdapter(ABC):
    @abstractmethod
    def status(self) -> VCSResult:
        raise NotImplementedError

    @abstractmethod
    def commit(self, message: str, paths: Sequence[Path]) -> VCSResult:
        raise NotImplementedError

    def snapshot(self, message: str, paths: Sequence[Path]) -> VCSResult:
        return self.commit(message, paths)

    def contains_paths(self, paths: Sequence[Path]) -> bool:
        """Whether every path can be represented by this VCS adapter.

        Adapters without a filesystem root retain the historical behavior.
        Filesystem-backed adapters should override this boundary check.
        """
        return True

    def ignores_paths(self, paths: Sequence[Path]) -> bool:
        """Whether the VCS ignores any of the paths, so ``commit`` cannot add them."""
        return False

    def create_task_workspace(self, task_id: str, project_path: Path) -> Path:
        """Current safe minimum shares the project; worktrees are a future adapter."""
        return Path(project_path).resolve()

    def cleanup_task_workspace(self, task_id: str, workspace: Path) -> None:
        """No-op because this adapter does not create an isolated workspace."""
