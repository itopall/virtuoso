"""Fast-forward-only update of a project's checked-out target branch (#88 P2-1).

The canonical repository's checked-out branch (for Virtuoso itself: master) is
brought up to the remote branch of the same name only when that is a pure
fast-forward: the working tree is clean, the fetched remote head descends from
the local head, and both heads are still the ones the operator saw. Anything
else (dirty tree, local commits the remote lacks, a diverged history, a head
that moved) is refused without touching the branch.
"""

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from virtuoso.core.remote_delivery import (
    COMMIT_PATTERN,
    validate_branch,
    validate_remote_name,
)
from virtuoso.git_command import DEFAULT_PROTOCOLS, git_executable, run_git
from virtuoso.process import ProcessRunner
from virtuoso.storage.locking import FileLock, LockTimeoutError


RELATIONS = ("synchronized", "behind", "local_ahead", "diverged", "unknown")


@dataclass(frozen=True)
class TargetSyncState:
    """What a fetch found, or what a fast-forward did, for one branch."""

    branch: str
    remote_name: str
    local_head: Optional[str]
    remote_head: Optional[str]
    relation: str
    clean: bool
    changed: bool = False
    reason: Optional[str] = None

    @property
    def can_fast_forward(self) -> bool:
        return self.reason is None and self.clean and self.relation == "behind"

    def to_dict(self):
        value = asdict(self)
        value["can_fast_forward"] = self.can_fast_forward
        return value


class TargetSyncError(Exception):
    """A refusal that leaves the branch untouched; ``reason`` is a stable code."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class GitTargetSync:
    lock_timeout_seconds = 30.0

    def __init__(self, *, process_runner=None, timeout_seconds=60, protocols=DEFAULT_PROTOCOLS):
        self.process_runner = process_runner or ProcessRunner()
        self.timeout_seconds = timeout_seconds
        self.protocols = tuple(protocols)
        self.executable = git_executable()

    def inspect(self, repository: Path, remote_name: str) -> TargetSyncState:
        """Fetch the remote branch and report how the local branch relates to it.

        Only the remote-tracking ref ``refs/remotes/<remote>/<branch>`` changes.
        """
        repository = Path(repository).resolve()
        validate_remote_name(remote_name)
        branch = self._branch(repository)
        local = self._head(repository, f"refs/heads/{branch}")
        clean = self._clean(repository)
        remote = self._fetch(repository, remote_name, branch)
        return TargetSyncState(
            branch, remote_name, local, remote,
            self._relation(repository, local, remote), clean,
        )

    def fast_forward(
        self, repository: Path, remote_name: str, *,
        expected_local_head: str, expected_remote_head: str,
    ) -> TargetSyncState:
        """Fast-forward the checked-out branch to ``expected_remote_head`` or refuse."""
        repository = Path(repository).resolve()
        validate_remote_name(remote_name)
        for value in (expected_local_head, expected_remote_head):
            if not isinstance(value, str) or not COMMIT_PATTERN.fullmatch(value):
                raise TargetSyncError("target_sync_expected_head_invalid")
        common = self._common_dir(repository)
        try:
            with FileLock(
                common / "virtuoso-worktrees.lock", owner="target-sync",
                timeout_seconds=self.lock_timeout_seconds, stale_after_seconds=300,
            ):
                return self._fast_forward_locked(
                    repository, remote_name, expected_local_head, expected_remote_head,
                )
        except LockTimeoutError as error:
            raise TargetSyncError("target_sync_repository_busy") from error

    def _fast_forward_locked(self, repository, remote_name, expected_local, expected_remote):
        branch = self._branch(repository)
        local = self._head(repository, f"refs/heads/{branch}")
        if local != expected_local:
            raise TargetSyncError("target_sync_local_head_changed")
        if not self._clean(repository):
            raise TargetSyncError("target_sync_worktree_dirty")
        remote = self._fetch(repository, remote_name, branch)
        if remote != expected_remote:
            raise TargetSyncError("target_sync_remote_head_changed")
        relation = self._relation(repository, local, remote)
        if relation in {"synchronized", "local_ahead"}:
            return TargetSyncState(branch, remote_name, local, remote, relation, True)
        if relation != "behind":
            raise TargetSyncError(
                "target_sync_diverged" if relation == "diverged" else "target_sync_relation_unknown"
            )
        merged = self._git(repository, ["merge", "--ff-only", "--no-edit", remote])
        after = self._head(repository, f"refs/heads/{branch}")
        if not merged.success or after != remote:
            raise TargetSyncError("target_sync_fast_forward_failed")
        return TargetSyncState(
            branch, remote_name, after, remote, "synchronized", True, changed=True,
        )

    def _branch(self, repository: Path) -> str:
        result = self._git(repository, ["symbolic-ref", "--quiet", "--short", "HEAD"])
        if not result.success or not result.stdout.strip():
            raise TargetSyncError("target_sync_detached_head")
        try:
            return validate_branch(result.stdout.strip())
        except ValueError as error:
            raise TargetSyncError("target_sync_branch_invalid") from error

    def _head(self, repository: Path, ref: str) -> Optional[str]:
        result = self._git(repository, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
        value = result.stdout.strip()
        return value if result.success and COMMIT_PATTERN.fullmatch(value) else None

    def _clean(self, repository: Path) -> bool:
        result = self._git(repository, ["status", "--porcelain=v1", "--untracked-files=all"])
        if not result.success:
            raise TargetSyncError("target_sync_status_failed")
        return not result.stdout.strip()

    def _common_dir(self, repository: Path) -> Path:
        result = self._git(repository, ["rev-parse", "--git-common-dir"])
        if not result.success or not result.stdout.strip():
            raise TargetSyncError("target_sync_repository_invalid")
        raw = Path(result.stdout.strip())
        return raw if raw.is_absolute() else (repository / raw).resolve()

    def _fetch(self, repository: Path, remote_name: str, branch: str) -> str:
        tracking = f"refs/remotes/{remote_name}/{branch}"
        result = self._git(
            repository,
            ["fetch", "--no-tags", "--no-recurse-submodules", "--quiet", remote_name,
             f"+refs/heads/{branch}:{tracking}"],
            credentials=True,
        )
        if not result.success:
            raise TargetSyncError(self._fetch_error(result))
        head = self._head(repository, tracking)
        if head is None:
            raise TargetSyncError("target_sync_remote_branch_missing")
        return head

    def _relation(self, repository: Path, local: Optional[str], remote: Optional[str]) -> str:
        if not local or not remote:
            return "unknown"
        if local == remote:
            return "synchronized"
        if self._git(repository, ["merge-base", "--is-ancestor", remote, local]).exit_code == 0:
            return "local_ahead"
        if self._git(repository, ["merge-base", "--is-ancestor", local, remote]).exit_code == 0:
            return "behind"
        return "diverged"

    @staticmethod
    def _fetch_error(result) -> str:
        text = f"{result.error_type or ''} {result.stderr or ''}".lower()
        if result.error_type in {"timeout", "unavailable"}:
            return "target_sync_remote_unavailable"
        if "authentication" in text or "could not read username" in text:
            return "target_sync_remote_auth_unavailable"
        if "couldn't find remote ref" in text:
            return "target_sync_remote_branch_missing"
        if "permission" in text or "denied" in text or "403" in text:
            return "target_sync_remote_permission_denied"
        return "target_sync_fetch_failed"

    def _git(self, repository: Path, arguments, *, credentials=False):
        return run_git(
            self.process_runner, arguments, executable=self.executable,
            credentials=credentials, protocols=self.protocols, actor="git-target-sync",
            cwd=Path(repository).resolve(), timeout_seconds=self.timeout_seconds,
            max_stdout_bytes=64 * 1024, max_stderr_bytes=16 * 1024,
        )
