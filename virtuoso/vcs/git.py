"""Git implementation that protects unrelated pre-staged changes."""

from pathlib import Path
from typing import List, Optional, Sequence

from virtuoso.git_command import git_executable, run_git
from virtuoso.process import ProcessRunner
from virtuoso.storage.locking import FileLock, LockTimeoutError

from .base import VCSAdapter, VCSResult


class GitAdapter(VCSAdapter):
    def __init__(
        self,
        repository_root: Path,
        git_directory: Path,
        *,
        process_runner: Optional[ProcessRunner] = None,
    ) -> None:
        self.repository_root = Path(repository_root).resolve()
        self.git_directory = Path(git_directory).resolve()
        self.process_runner = process_runner or ProcessRunner()
        self.executable = git_executable()

    @classmethod
    def discover(cls, path: Path) -> "GitAdapter":
        runner = ProcessRunner()
        cwd = Path(path).resolve()
        root = run_git(
            runner,
            ["rev-parse", "--show-toplevel"],
            actor="git",
            cwd=cwd,
            timeout_seconds=10,
        )
        git_dir = run_git(
            runner,
            ["rev-parse", "--absolute-git-dir"],
            actor="git",
            cwd=cwd,
            timeout_seconds=10,
        )
        if not root.success or not git_dir.success:
            raise ValueError(root.stderr or git_dir.stderr or "Not a Git repository")
        return cls(Path(root.stdout.strip()), Path(git_dir.stdout.strip()), process_runner=runner)

    def _run(self, arguments: Sequence[str]):
        return run_git(
            self.process_runner,
            arguments,
            executable=self.executable,
            actor="git",
            cwd=self.repository_root,
            timeout_seconds=30,
        )

    def _pathspecs(self, paths: Sequence[Path]) -> List[str]:
        if not paths:
            raise ValueError("At least one commit path is required")
        pathspecs = []
        for raw_path in paths:
            path = Path(raw_path)
            resolved = (
                path.resolve()
                if path.is_absolute()
                else (self.repository_root / path).resolve()
            )
            try:
                relative = resolved.relative_to(self.repository_root)
            except ValueError as error:
                raise ValueError(f"VCS path escapes repository: {raw_path}") from error
            pathspecs.append(relative.as_posix())
        return pathspecs

    def contains_paths(self, paths: Sequence[Path]) -> bool:
        try:
            self._pathspecs(paths)
        except ValueError:
            return False
        return True

    def ignores_paths(self, paths: Sequence[Path]) -> bool:
        try:
            pathspecs = self._pathspecs(paths)
        except ValueError:
            return False
        # Exit 0: at least one path is ignored; 1: none is; other: error.
        return self._run(["check-ignore", "-q", "--", *pathspecs]).exit_code == 0

    def status(self) -> VCSResult:
        result = self._run(["status", "--porcelain"])
        return VCSResult(
            success=result.success,
            changed=bool(result.stdout.strip()),
            stdout=result.stdout,
            stderr=result.stderr,
            error_type=result.error_type,
        )

    def commit(self, message: str, paths: Sequence[Path]) -> VCSResult:
        pathspecs = self._pathspecs(paths)
        try:
            with FileLock(
                self.git_directory / "virtuoso.lock",
                owner="git-commit",
                timeout_seconds=10,
                stale_after_seconds=3600,
            ):
                added = self._run(["add", "--", *pathspecs])
                if not added.success:
                    return _failure(added.stderr, added.error_type)

                changed = self._run(
                    ["diff", "--cached", "--quiet", "--", *pathspecs]
                )
                if changed.exit_code == 0:
                    return VCSResult(success=True, changed=False)
                if changed.exit_code != 1:
                    return _failure(changed.stderr, changed.error_type)

                committed = self._run(
                    ["commit", "--only", "-m", message, "--", *pathspecs]
                )
                if not committed.success:
                    return _failure(committed.stderr, committed.error_type)
                revision = self._run(["rev-parse", "HEAD"])
                return VCSResult(
                    success=revision.success,
                    changed=True,
                    commit_hash=revision.stdout.strip() if revision.success else None,
                    stdout=committed.stdout,
                    stderr=revision.stderr,
                    error_type=revision.error_type,
                )
        except LockTimeoutError as error:
            return VCSResult(False, stderr=str(error), error_type="lock_timeout")


def _failure(stderr: str, error_type: Optional[str]) -> VCSResult:
    return VCSResult(False, stderr=stderr, error_type=error_type or "git_error")
