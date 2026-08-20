"""Preserve-first Git worktree implementation for task workspaces."""

import re
import shutil
import uuid
import difflib
import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Sequence, Set, Tuple

from virtuoso.core.models import (
    SnapshotResult,
    WorkspaceDiff,
    WorkspaceState,
    WorkspaceStatus,
)
from virtuoso.core.workspaces import TaskWorkspaceManager, WorkspaceError
from virtuoso.process import ProcessRunner
from virtuoso.storage.locking import FileLock, LockTimeoutError
from virtuoso.storage.project_store import ProjectBoundaryError, ProjectStore
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.vcs.base import CleanupInspection, CleanupRemoval


SAFE_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class GitWorktreeManager(TaskWorkspaceManager):
    def __init__(
        self,
        projects_root: Path,
        worktree_root: Path,
        *,
        process_runner: Optional[ProcessRunner] = None,
    ) -> None:
        self.projects_root = Path(projects_root).resolve()
        self.worktree_root = Path(worktree_root).resolve()
        try:
            self.worktree_root.relative_to(self.projects_root)
        except ValueError as error:
            raise ProjectBoundaryError(
                "Worktree root must be inside the configured projects root"
            ) from error
        self.process_runner = process_runner or ProcessRunner()
        self.executable = shutil.which("git") or "git"

    def create_workspace(
        self,
        project: ProjectStore,
        task_id: str,
        attempt: int,
        *,
        owner_supervisor_id: Optional[str] = None,
        dependency_snapshots=(),
        composition_order=(),
    ) -> WorkspaceState:
        if not SAFE_TASK_ID.fullmatch(task_id) or attempt <= 0:
            raise WorkspaceError(
                "Invalid task workspace identity", error_type="workspace_invalid"
            )
        project.tasks_dir.joinpath(task_id, "state.json").resolve().relative_to(
            project.tasks_dir.resolve()
        )
        workspace_id = f"workspace_{uuid.uuid4().hex}"
        short_task = task_id.removeprefix("task_")[:12]
        branch = (
            f"virtuoso/task/{short_task}/attempt-{attempt}-{workspace_id[-8:]}"
        )
        destination = self._destination(
            project.project_name, task_id, attempt, workspace_id
        )
        repository = self._relative(project.project_path)
        path = self._relative(destination)
        state = WorkspaceState(
            schema_version=1,
            workspace_id=workspace_id,
            project=project.project_name,
            task_id=task_id,
            attempt=attempt,
            repository=repository,
            path=path,
            branch=branch,
            base_revision="",
            created_at=_utc_now(),
            owner_supervisor_id=owner_supervisor_id,
            dependency_snapshots=list(dependency_snapshots),
            composition_order=list(composition_order),
        )
        store = WorkspaceStore(project)
        store.create(state)
        try:
            repository_root, common_dir = self._discover_repository(
                project.project_path
            )
            if repository_root != project.project_path.resolve():
                raise WorkspaceError(
                    "Project path must be the Git repository root",
                    error_type="workspace_invalid",
                )
            dirty = self._git(
                project.project_path,
                [
                    "status",
                    "--porcelain=v1",
                    "--untracked-files=all",
                    "--",
                    ".",
                    ":(exclude).ai",
                    ":(exclude).ai/**",
                ],
            )
            if not dirty.success:
                raise WorkspaceError(
                    dirty.stderr or "Cannot inspect canonical repository",
                    error_type="workspace_create_failed",
                )
            if dirty.stdout.strip():
                raise WorkspaceError(
                    "Canonical repository has user-code changes outside .ai",
                    error_type="workspace_dirty_repository",
                )
            revision = self._git(project.project_path, ["rev-parse", "HEAD"])
            if not revision.success or not revision.stdout.strip():
                raise WorkspaceError(
                    revision.stderr or "Repository has no usable HEAD",
                    error_type="workspace_create_failed",
                )
            state = store.update(
                task_id,
                workspace_id,
                base_revision=revision.stdout.strip(),
            )
            destination.parent.mkdir(parents=True, exist_ok=True)
            with self._repository_lock(common_dir, workspace_id):
                created = self._git(
                    project.project_path,
                    [
                        "worktree",
                        "add",
                        "-b",
                        branch,
                        str(destination),
                        state.base_revision,
                    ],
                    timeout_seconds=60,
                )
                if created.success:
                    sparse = self._git(
                        destination,
                        [
                            "sparse-checkout",
                            "set",
                            "--no-cone",
                            "/*",
                            "!/.ai/",
                        ],
                        timeout_seconds=60,
                    )
                else:
                    sparse = None
            if not created.success:
                raise WorkspaceError(
                    created.stderr or "git worktree add failed",
                    error_type="workspace_create_failed",
                )
            if sparse is None or not sparse.success:
                raise WorkspaceError(
                    (sparse.stderr if sparse is not None else "")
                    or "Cannot exclude canonical .ai state from task worktree",
                    error_type="workspace_create_failed",
                )
            if dependency_snapshots:
                state = self._compose_dependencies(
                    project, store, state, destination, tuple(dependency_snapshots)
                )
            state = store.update(
                task_id, workspace_id, status=WorkspaceStatus.READY
            )
            return self.validate_workspace(project, state)
        except WorkspaceError as error:
            store.update(
                task_id,
                workspace_id,
                status=WorkspaceStatus.INVALID,
                last_error=str(error)[:1000],
            )
            raise
        except (OSError, ValueError, LockTimeoutError) as error:
            store.update(
                task_id,
                workspace_id,
                status=WorkspaceStatus.INVALID,
                last_error=str(error)[:1000],
            )
            raise WorkspaceError(
                str(error), error_type="workspace_create_failed"
            ) from error

    def _compose_dependencies(self, project, store, state, destination, snapshots):
        for snapshot in snapshots:
            if not re.fullmatch(r"[0-9a-f]{40,64}", snapshot):
                raise WorkspaceError("Dependency snapshot is invalid", error_type="dependency_snapshot_invalid")
            exists = self._git(destination, ["cat-file", "-e", f"{snapshot}^{{commit}}"])
            if not exists.success:
                raise WorkspaceError("Dependency snapshot is unavailable", error_type="dependency_snapshot_invalid")
            applied = self._git(destination, ["cherry-pick", "--no-commit", snapshot], timeout_seconds=60)
            if not applied.success:
                conflicts = self._git(destination, ["diff", "--name-only", "--diff-filter=U"])
                store.update(state.task_id, state.workspace_id,
                             dependency_conflicts=sorted(conflicts.stdout.splitlines()) if conflicts.success else [],
                             last_error="dependency_conflict")
                raise WorkspaceError("dependency_conflict", error_type="dependency_conflict")
        committed = self._git(destination, ["commit", "-m", f"virtuoso(plan): compose dependencies for {state.task_id}"], timeout_seconds=60)
        if not committed.success:
            raise WorkspaceError(committed.stderr or "Cannot commit composed dependency base", error_type="dependency_composition_failed")
        resolved = self._git(destination, ["rev-parse", "HEAD"])
        commit = resolved.stdout.strip()
        if not resolved.success or not re.fullmatch(r"[0-9a-f]{40,64}", commit):
            raise WorkspaceError("Composed base commit is invalid", error_type="dependency_composition_failed")
        return store.update(state.task_id, state.workspace_id, base_revision=commit, composed_base_commit=commit)

    def validate_workspace(
        self, project: ProjectStore, workspace: WorkspaceState
    ) -> WorkspaceState:
        if workspace.project != project.project_name:
            raise WorkspaceError(
                "Workspace project identity mismatch",
                error_type="workspace_invalid",
            )
        path = self._resolve_workspace_path(workspace.path)
        repository = self._resolve_project_path(workspace.repository)
        if repository != project.project_path.resolve() or not path.is_dir():
            raise WorkspaceError(
                "Workspace repository/path is unavailable",
                error_type="workspace_invalid",
            )
        repository_root, common_dir = self._discover_repository(repository)
        workspace_root, workspace_common = self._discover_repository(path)
        if repository_root != repository or workspace_root != path:
            raise WorkspaceError(
                "Workspace is not a Git worktree root",
                error_type="workspace_invalid",
            )
        if common_dir != workspace_common:
            raise WorkspaceError(
                "Workspace Git common directory mismatch",
                error_type="workspace_invalid",
            )
        branch = self._git(path, ["branch", "--show-current"])
        if not branch.success or branch.stdout.strip() != workspace.branch:
            raise WorkspaceError(
                "Workspace branch mismatch", error_type="workspace_invalid"
            )
        return workspace

    def mark_in_use(
        self,
        project: ProjectStore,
        task_id: str,
        workspace_id: str,
        run_id: str,
    ) -> WorkspaceState:
        state = WorkspaceStore(project).get(task_id, workspace_id)
        self.validate_workspace(project, state)
        return WorkspaceStore(project).update(
            task_id,
            workspace_id,
            status=WorkspaceStatus.IN_USE,
            owner_run_id=run_id,
        )

    def complete_workspace(
        self, project: ProjectStore, task_id: str, workspace_id: str
    ) -> WorkspaceState:
        store = WorkspaceStore(project)
        state = store.get(task_id, workspace_id)
        path = self._resolve_workspace_path(state.path)
        self.validate_workspace(project, state)
        status = self._git(
            path, ["status", "--porcelain=v1", "-z", "--untracked-files=all"]
        )
        names = self._git(
            path, ["diff", "--name-only", state.base_revision, "--"]
        )
        numstat = self._git(
            path, ["diff", "--numstat", state.base_revision, "--"]
        )
        if not status.success or not names.success or not numstat.success:
            error = status.stderr or names.stderr or numstat.stderr or "git diff failed"
            return store.update(
                task_id,
                workspace_id,
                status=WorkspaceStatus.INVALID,
                last_error=error[:1000],
            )
        changed = set(line for line in names.stdout.splitlines() if line)
        changed.update(self._status_paths(status.stdout))
        insertions, deletions = self._numstat(numstat.stdout)
        return store.update(
            task_id,
            workspace_id,
            status=WorkspaceStatus.COMPLETED,
            completed_at=_utc_now(),
            changed_files=sorted(changed),
            insertions=insertions,
            deletions=deletions,
            git_status=status.stdout[:4000],
            last_error=None,
        )

    def list_workspaces(
        self, project: ProjectStore, task_id: Optional[str] = None
    ) -> List[WorkspaceState]:
        records, _ = WorkspaceStore(project).scan(task_id)
        return records

    def workspace_path(self, workspace: WorkspaceState) -> Path:
        return self._resolve_workspace_path(workspace.path)

    def fingerprint_workspace(
        self, project: ProjectStore, workspace: WorkspaceState
    ) -> str:
        self.validate_workspace(project, workspace)
        path = self.workspace_path(workspace)
        listed = self._git(
            path, ["ls-files", "-co", "--exclude-standard", "-z"]
        )
        if not listed.success:
            raise WorkspaceError(
                listed.stderr or "Cannot enumerate workspace files",
                error_type="workspace_invalid",
            )
        digest = hashlib.sha256()
        for raw in sorted(item for item in listed.stdout.split("\0") if item):
            relative = Path(raw)
            unresolved = path / relative
            candidate = unresolved.resolve(strict=False)
            try:
                candidate.relative_to(path)
            except ValueError as error:
                raise WorkspaceError(
                    "Workspace file escapes root", error_type="workspace_invalid"
                ) from error
            digest.update(raw.encode("utf-8", errors="surrogateescape"))
            digest.update(b"\0")
            if not unresolved.exists() and not unresolved.is_symlink():
                digest.update(b"<deleted>")
                continue
            stat = unresolved.lstat()
            digest.update(f"mode:{stat.st_mode:o}".encode("ascii"))
            digest.update(b"\0")
            if unresolved.is_symlink():
                digest.update(os.readlink(unresolved).encode("utf-8", errors="replace"))
                continue
            if not candidate.is_file():
                continue
            with candidate.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            digest.update(b"\0")
        return f"sha256:{digest.hexdigest()}"

    def inspect_diff(
        self, project: ProjectStore, workspace: WorkspaceState, max_bytes: int
    ) -> WorkspaceDiff:
        if max_bytes <= 0:
            raise ValueError("Diff limit must be positive")
        self.validate_workspace(project, workspace)
        path = self.workspace_path(workspace)
        tracked = self._git(
            path,
            ["diff", "--no-ext-diff", "--no-color", workspace.base_revision, "--"],
            timeout_seconds=60,
        )
        if tracked.exit_code not in {0, None}:
            raise WorkspaceError(
                tracked.stderr or "Cannot inspect workspace diff",
                error_type="workspace_invalid",
            )
        parts = [tracked.stdout]
        untracked = self._git(path, ["ls-files", "--others", "--exclude-standard", "-z"])
        if not untracked.success:
            raise WorkspaceError(
                untracked.stderr or "Cannot inspect untracked files",
                error_type="workspace_invalid",
            )
        for raw in sorted(item for item in untracked.stdout.split("\0") if item):
            candidate = (path / raw).resolve()
            try:
                candidate.relative_to(path)
            except ValueError as error:
                raise WorkspaceError("Diff path escapes workspace", error_type="workspace_invalid") from error
            data = candidate.read_bytes()
            if b"\0" in data:
                parts.append(f"\nBinary file {raw} (untracked, {len(data)} bytes)\n")
                continue
            text = data.decode("utf-8", errors="replace").splitlines(keepends=True)
            parts.append("".join(difflib.unified_diff([], text, fromfile="/dev/null", tofile=f"b/{raw}")))
        encoded = "".join(parts).encode("utf-8", errors="replace")
        truncated = len(encoded) > max_bytes
        bounded = encoded[:max_bytes].decode("utf-8", errors="replace")
        return WorkspaceDiff(
            workspace.workspace_id,
            bounded,
            list(workspace.changed_files),
            truncated,
            len(encoded),
        )

    def snapshot_workspace(
        self, project: ProjectStore, workspace: WorkspaceState
    ) -> SnapshotResult:
        if workspace.status != WorkspaceStatus.COMPLETED:
            raise WorkspaceError(
                "Workspace must be completed before snapshot",
                error_type="workspace_invalid",
            )
        self.validate_workspace(project, workspace)
        path = self.workspace_path(workspace)
        _, common_dir = self._discover_repository(path)
        with self._repository_lock(common_dir, workspace.workspace_id):
            branch = self._git(path, ["branch", "--show-current"])
            if not branch.success or branch.stdout.strip() != workspace.branch:
                raise WorkspaceError("Workspace branch mismatch", error_type="workspace_invalid")
            dirty = self._git(path, ["status", "--porcelain=v1", "--untracked-files=all"])
            if not dirty.success:
                raise WorkspaceError(dirty.stderr or "Cannot inspect snapshot", error_type="snapshot_failed")
            head = self._git(path, ["rev-parse", "HEAD"])
            if not dirty.stdout.strip():
                if workspace.snapshot_commit and head.stdout.strip() == workspace.snapshot_commit:
                    return SnapshotResult(workspace.snapshot_commit, False)
                raise WorkspaceError("Workspace has no changes to snapshot", error_type="snapshot_no_changes")
            staged = self._git(path, ["add", "-A", "--", "."])
            if not staged.success:
                raise WorkspaceError(staged.stderr or "Cannot stage snapshot", error_type="snapshot_failed")
            committed = self._git(
                path,
                ["commit", "-m", f"virtuoso(task): snapshot {workspace.task_id} attempt {workspace.attempt}"],
                timeout_seconds=60,
            )
            if not committed.success:
                raise WorkspaceError(committed.stderr or "Snapshot commit failed", error_type="snapshot_failed")
            resolved = self._git(path, ["rev-parse", "HEAD"])
            commit = resolved.stdout.strip()
            if not resolved.success or not re.fullmatch(r"[0-9a-f]{40,64}", commit):
                raise WorkspaceError("Snapshot commit hash is invalid", error_type="snapshot_failed")
            WorkspaceStore(project).update(
                workspace.task_id, workspace.workspace_id, snapshot_commit=commit
            )
            return SnapshotResult(commit, True)

    def inspect_snapshot_diff(
        self, project: ProjectStore, workspace: WorkspaceState, max_bytes: int
    ) -> WorkspaceDiff:
        if max_bytes <= 0 or not workspace.snapshot_commit:
            raise WorkspaceError(
                "Snapshot diff requires a bounded committed snapshot",
                error_type="snapshot_required",
            )
        self.validate_workspace(project, workspace)
        path = self.workspace_path(workspace)
        head = self._git(path, ["rev-parse", "HEAD"])
        if not head.success or head.stdout.strip() != workspace.snapshot_commit:
            raise WorkspaceError("Snapshot commit is not workspace HEAD", error_type="snapshot_stale")
        names = self._git(
            path,
            ["diff", "--name-only", workspace.base_revision, workspace.snapshot_commit, "--"],
        )
        patch = self.process_runner.run(
            [
                self.executable, "diff", "--no-ext-diff", "--no-color",
                workspace.base_revision, workspace.snapshot_commit, "--",
            ],
            actor="git-worktree",
            cwd=path,
            timeout_seconds=60,
            max_stdout_bytes=max_bytes,
            max_stderr_bytes=8192,
        )
        if not names.success or (not patch.success and patch.error_type != "output_limit"):
            raise WorkspaceError(
                names.stderr or patch.stderr or "Cannot inspect snapshot diff",
                error_type="snapshot_diff_failed",
            )
        changed = tuple(line for line in names.stdout.splitlines() if line)
        return WorkspaceDiff(
            workspace.workspace_id,
            patch.stdout,
            list(changed),
            patch.error_type == "output_limit",
            (
                max_bytes + 1
                if patch.error_type == "output_limit"
                else len(patch.stdout.encode("utf-8", errors="replace"))
            ),
        )

    def workspace_is_clean(
        self, project: ProjectStore, workspace: WorkspaceState
    ) -> bool:
        self.validate_workspace(project, workspace)
        path = self.workspace_path(workspace)
        status = self._git(
            path, ["status", "--porcelain=v1", "--untracked-files=all"]
        )
        if not status.success:
            raise WorkspaceError(
                status.stderr or "Cannot inspect workspace cleanliness",
                error_type="workspace_invalid",
            )
        return not status.stdout.strip()

    def inspect_for_cleanup(
        self, project: ProjectStore, workspace: WorkspaceState
    ) -> CleanupInspection:
        try:
            path = self._resolve_workspace_path(workspace.path)
            repository = self._resolve_project_path(workspace.repository)
            repository_root, common_dir = self._discover_repository(repository)
            if repository_root != project.project_path.resolve():
                return CleanupInspection(False, path.exists(), False, reason="cleanup_ownership_invalid")
            registered = self._registered_worktree(repository, path)
            if not path.exists():
                return CleanupInspection(
                    registered is None,
                    False,
                    False,
                    reason=(
                        "cleanup_workspace_missing"
                        if registered is None
                        else "cleanup_worktree_registration_stale"
                    ),
                )
            self.validate_workspace(project, workspace)
            if registered != workspace.branch:
                return CleanupInspection(False, True, False, reason="cleanup_ownership_invalid")
            status = self._git(
                path, ["status", "--porcelain=v1", "-z", "--untracked-files=all"]
            )
            head = self._git(path, ["rev-parse", "HEAD"])
            if not status.success or not head.success:
                return CleanupInspection(False, True, False, reason="cleanup_workspace_invalid")
            clean = not status.stdout
            digest = hashlib.sha256()
            for value in (
                workspace.workspace_id,
                workspace.status.value,
                workspace.path,
                workspace.branch,
                head.stdout.strip(),
                status.stdout,
                str(common_dir),
            ):
                digest.update(value.encode("utf-8", errors="replace"))
                digest.update(b"\0")
            return CleanupInspection(
                True,
                True,
                clean,
                fingerprint=f"sha256:{digest.hexdigest()}",
                head=head.stdout.strip(),
                branch=workspace.branch,
                estimated_bytes=self._estimated_bytes(path),
                reason=None if clean else "cleanup_workspace_dirty",
            )
        except (OSError, ValueError, WorkspaceError):
            return CleanupInspection(False, False, False, reason="cleanup_workspace_invalid")

    def remove_worktree(
        self,
        project: ProjectStore,
        workspace: WorkspaceState,
        expected_fingerprint: str,
        plan_id: str,
    ) -> CleanupRemoval:
        repository = self._resolve_project_path(workspace.repository)
        _, common_dir = self._discover_repository(repository)
        try:
            with self._repository_lock(common_dir, plan_id):
                inspected = self.inspect_for_cleanup(project, workspace)
                if not inspected.exists:
                    return CleanupRemoval(
                        inspected.valid, False, reason="cleanup_already_removed"
                        if inspected.valid else inspected.reason
                    )
                if not inspected.valid:
                    return CleanupRemoval(False, False, reason=inspected.reason)
                if not inspected.clean:
                    return CleanupRemoval(False, False, reason="cleanup_workspace_dirty")
                if inspected.fingerprint != expected_fingerprint:
                    return CleanupRemoval(False, False, reason="cleanup_plan_stale")
                removed = self._git(
                    repository,
                    ["worktree", "remove", str(self.workspace_path(workspace))],
                    timeout_seconds=60,
                )
                if not removed.success:
                    return CleanupRemoval(False, False, reason="cleanup_worktree_remove_failed")
                return CleanupRemoval(
                    True, True, reclaimed_bytes=inspected.estimated_bytes
                )
        except LockTimeoutError:
            return CleanupRemoval(False, False, reason="cleanup_lock_timeout")

    def _registered_worktree(
        self, repository: Path, expected_path: Path
    ) -> Optional[str]:
        result = self._git(repository, ["worktree", "list", "--porcelain"])
        if not result.success:
            raise WorkspaceError(
                "Cannot inspect Git worktrees", error_type="workspace_invalid"
            )
        selected = None
        branch = None
        for line in [*result.stdout.splitlines(), ""]:
            if line.startswith("worktree "):
                selected = Path(line.removeprefix("worktree ")).resolve()
                branch = None
            elif line.startswith("branch refs/heads/"):
                branch = line.removeprefix("branch refs/heads/")
            elif not line:
                if selected == expected_path:
                    return branch or "(detached)"
                selected = None
                branch = None
        return None

    @staticmethod
    def _estimated_bytes(root: Path, limit: int = 10000) -> int:
        total = 0
        seen = 0
        for directory, names, files in os.walk(root, followlinks=False):
            entries = [*names, *files]
            for name in entries:
                seen += 1
                if seen > limit:
                    return total
                path = Path(directory) / name
                try:
                    if path.is_symlink():
                        total += path.lstat().st_size
                    elif path.is_file():
                        total += path.stat().st_size
                except OSError:
                    continue
        return total

    def _discover_repository(self, path: Path) -> Tuple[Path, Path]:
        root = self._git(path, ["rev-parse", "--show-toplevel"])
        common = self._git(path, ["rev-parse", "--git-common-dir"])
        if not root.success or not common.success:
            raise WorkspaceError(
                root.stderr or common.stderr or "Project is not a Git repository",
                error_type="workspace_non_git_repository",
            )
        root_path = Path(root.stdout.strip()).resolve()
        raw_common = Path(common.stdout.strip())
        common_path = (
            raw_common.resolve()
            if raw_common.is_absolute()
            else (Path(path).resolve() / raw_common).resolve()
        )
        return root_path, common_path

    def _git(
        self,
        cwd: Path,
        arguments: Sequence[str],
        *,
        timeout_seconds: float = 30,
    ):
        return self.process_runner.run(
            [self.executable, *arguments],
            actor="git-worktree",
            cwd=Path(cwd).resolve(),
            timeout_seconds=timeout_seconds,
        )

    def _destination(
        self,
        project: str,
        task_id: str,
        attempt: int,
        workspace_id: str,
    ) -> Path:
        destination = (
            self.worktree_root
            / project
            / task_id
            / f"attempt-{attempt}-{workspace_id[-8:]}"
        ).resolve()
        try:
            destination.relative_to(self.worktree_root)
        except ValueError as error:
            raise ProjectBoundaryError("Worktree destination escapes root") from error
        return destination

    def _relative(self, path: Path) -> str:
        resolved = Path(path).resolve()
        try:
            return resolved.relative_to(self.projects_root).as_posix()
        except ValueError as error:
            raise ProjectBoundaryError("Workspace path escapes projects root") from error

    def _resolve_project_path(self, value: str) -> Path:
        raw = Path(value)
        if raw.is_absolute():
            raise WorkspaceError(
                "Absolute workspace metadata path is invalid",
                error_type="workspace_invalid",
            )
        resolved = (self.projects_root / raw).resolve()
        try:
            resolved.relative_to(self.projects_root)
        except ValueError as error:
            raise WorkspaceError(
                "Workspace metadata path escapes projects root",
                error_type="workspace_invalid",
            ) from error
        return resolved

    def _resolve_workspace_path(self, value: str) -> Path:
        resolved = self._resolve_project_path(value)
        try:
            resolved.relative_to(self.worktree_root)
        except ValueError as error:
            raise WorkspaceError(
                "Workspace path escapes configured worktree root",
                error_type="workspace_invalid",
            ) from error
        return resolved

    @staticmethod
    def _status_paths(output: str) -> Set[str]:
        paths: Set[str] = set()
        records = output.split("\0")
        index = 0
        while index < len(records):
            record = records[index]
            index += 1
            if not record:
                continue
            status = record[:2]
            path = record[3:] if len(record) > 3 else ""
            if path:
                paths.add(path)
            if "R" in status or "C" in status:
                if index < len(records) and records[index]:
                    paths.add(records[index])
                index += 1
        return paths

    @staticmethod
    def _numstat(output: str) -> Tuple[int, int]:
        insertions = deletions = 0
        for line in output.splitlines():
            parts = line.split("\t", 2)
            if len(parts) < 3:
                continue
            if parts[0].isdigit():
                insertions += int(parts[0])
            if parts[1].isdigit():
                deletions += int(parts[1])
        return insertions, deletions

    @staticmethod
    def _repository_lock(common_dir: Path, workspace_id: str) -> FileLock:
        return FileLock(
            common_dir / "virtuoso-worktrees.lock",
            owner=f"worktree:{workspace_id}",
            timeout_seconds=30,
            stale_after_seconds=300,
        )
