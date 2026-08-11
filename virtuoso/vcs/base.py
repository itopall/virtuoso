"""Vendor-neutral VCS boundary."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence


@dataclass(frozen=True)
class VCSResult:
    success: bool
    changed: bool = False
    commit_hash: Optional[str] = None
    stdout: str = ""
    stderr: str = ""
    error_type: Optional[str] = None


class VCSAdapter(ABC):
    @abstractmethod
    def status(self) -> VCSResult:
        raise NotImplementedError

    @abstractmethod
    def commit(self, message: str, paths: Sequence[Path]) -> VCSResult:
        raise NotImplementedError

    def snapshot(self, message: str, paths: Sequence[Path]) -> VCSResult:
        return self.commit(message, paths)

    def create_task_workspace(self, task_id: str, project_path: Path) -> Path:
        """Current safe minimum shares the project; worktrees are a future adapter."""
        return Path(project_path).resolve()

    def cleanup_task_workspace(self, task_id: str, workspace: Path) -> None:
        """No-op because this adapter does not create an isolated workspace."""
