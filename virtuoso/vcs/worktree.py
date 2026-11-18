"""Preserve-first Git worktree implementation for task workspaces."""

import re
import uuid
import difflib
import hashlib
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Sequence, Set, Tuple

from virtuoso.core.models import (
    SnapshotResult,
    WorkspaceDiff,
    WorkspaceState,
    WorkspaceStatus,
)
from virtuoso.core.product_changes import ProductArtifactFilter
from virtuoso.core.workspaces import TaskWorkspaceManager, WorkspaceError
from virtuoso.git_command import git_executable, run_git
from virtuoso.process import ProcessRunner
from virtuoso.storage.locking import FileLock, LockTimeoutError
from virtuoso.storage.project_store import ProjectBoundaryError, ProjectStore
from virtuoso.storage.untrusted import (
    UNTRUSTED_LINK,
    UNTRUSTED_MISSING,
    UNTRUSTED_NOT_REGULAR,
    UNTRUSTED_REPLACED,
    UntrustedFileError,
    open_untrusted_file,
    read_untrusted_prefix,
)
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.vcs.base import CleanupInspection, CleanupRemoval


SAFE_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
MAX_UNTRACKED_STAT_BYTES = 1024 * 1024
# inspect_diff: an untracked entry changed between its checks and its read.
WORKSPACE_CHANGED_DURING_READ = "workspace_changed_during_read"
# What the untrusted reader says of a regular file that is gone, became a
# link or became something else after lstat saw it.
CHANGED_DURING_READ_CODES = frozenset({
    UNTRUSTED_MISSING, UNTRUSTED_LINK, UNTRUSTED_NOT_REGULAR, UNTRUSTED_REPLACED,
})


def _changed_during_read() -> WorkspaceError:
    return WorkspaceError(WORKSPACE_CHANGED_DURING_READ, error_type=WORKSPACE_CHANGED_DURING_READ)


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
        self.executable = git_executable()
        self.product_filter = ProductArtifactFilter()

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
                ],
            )
            if not dirty.success:
                raise WorkspaceError(
                    dirty.stderr or "Cannot inspect canonical repository",
                    error_type="workspace_create_failed",
                )
            if dirty.stdout.strip():
                raise WorkspaceError(
                    "Canonical repository has user or project-authored changes",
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
            if carried_snapshot is not None:
                state = self._carry_continuation_snapshot(
                    project, store, state, destination, task_id, attempt,
                    dict(carried_snapshot),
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
        staged = self._git(destination, ["diff", "--cached", "--quiet"])
        if staged.exit_code not in {0, 1}:
            raise WorkspaceError(
                staged.stderr or "Cannot inspect composed dependency base",
                error_type="dependency_composition_failed",
            )
        if staged.exit_code == 1:
            committed = self._git(destination, ["commit", "-m", f"virtuoso(plan): compose dependencies for {state.task_id}"], timeout_seconds=60)
            if not committed.success:
                raise WorkspaceError(committed.stderr or "Cannot commit composed dependency base", error_type="dependency_composition_failed")
        resolved = self._git(destination, ["rev-parse", "HEAD"])
        commit = resolved.stdout.strip()
        if not resolved.success or not re.fullmatch(r"[0-9a-f]{40,64}", commit):
            raise WorkspaceError("Composed base commit is invalid", error_type="dependency_composition_failed")
        return store.update(state.task_id, state.workspace_id, base_revision=commit, composed_base_commit=commit)

    def _carry_continuation_snapshot(
        self, project, store, state, destination, task_id, attempt, carried
    ):
        """Compose the parent's own bound source-attempt snapshot (fail closed).

        The caller has re-verified the canonical continuation binding.  Here the
        Git objects themselves are checked: the snapshot must descend from the
        bound source base, belong to the same task's earlier attempt, contain no
        merges, symlinks, gitlinks or coordination paths, and apply cleanly.
        """
        def fail(message, error_type="continuation_snapshot_invalid"):
            raise WorkspaceError(message, error_type=error_type)
        commit_re = r"[0-9a-f]{40,64}"
        snapshot = str(carried.get("snapshot_commit") or "")
        source_base = str(carried.get("base_revision") or "")
        source_attempt = carried.get("attempt")
        if (
            not re.fullmatch(commit_re, snapshot)
            or not re.fullmatch(commit_re, source_base)
            or not isinstance(source_attempt, int)
            or source_attempt != attempt - 1
            or not str(carried.get("continuation_id") or "").startswith("continuation_")
        ):
            fail("Continuation snapshot binding is invalid")
        try:
            source = store.get(task_id, str(carried.get("workspace_id")))
        except (OSError, ValueError, TypeError):
            fail("Continuation source workspace is unavailable")
        if (
            source.task_id != task_id
            or source.project != project.project_name
            or source.attempt != source_attempt
            or source.snapshot_commit != snapshot
            or source.base_revision != source_base
        ):
            fail("Continuation snapshot does not match its source workspace",
                 "continuation_snapshot_mismatch")
        for commit in (snapshot, source_base):
            if not self._git(destination, ["cat-file", "-e", f"{commit}^{{commit}}"]).success:
                fail("Continuation snapshot is unavailable")
        if not self._git(destination, ["merge-base", "--is-ancestor", source_base, snapshot]).success:
            fail("Continuation snapshot does not descend from its source base",
                 "continuation_snapshot_mismatch")
        merges = self._git(destination, ["rev-list", "--merges", f"{source_base}..{snapshot}"])
        commits = self._git(destination, ["rev-list", "--reverse", f"{source_base}..{snapshot}"])
        listed = [item for item in commits.stdout.split() if item] if commits.success else []
        if not merges.success or merges.stdout.strip() or not commits.success or not listed:
            fail("Continuation snapshot history is not a linear change set")
        if len(listed) > 50:
            fail("Continuation snapshot history is too long")
        raw = self._git(destination, ["diff", "--raw", "-z", "--no-renames", source_base, snapshot])
        if not raw.success:
            fail(raw.stderr or "Cannot inspect continuation snapshot")
        fields = raw.stdout.split("\0")
        changed = []
        index = 0
        while index + 1 < len(fields):
            meta, name = fields[index], fields[index + 1]
            index += 2
            if not meta.startswith(":"):
                fail("Continuation snapshot diff is malformed")
            parts = meta[1:].split()
            modes = {parts[0], parts[1]} if len(parts) >= 2 else set()
            if modes & {"120000", "160000"}:
                fail("Continuation snapshot contains a symlink or gitlink",
                     "continuation_snapshot_unsafe_path")
            normalized = name.replace("\\", "/")
            if (
                normalized.startswith("/")
                or any(part in {"", ".", "..", ".git"} for part in normalized.split("/"))
                or normalized == ".ai" or normalized.startswith(".ai/")
                or normalized.startswith(".virtuoso-")
            ):
                fail("Continuation snapshot contains an unsafe path",
                     "continuation_snapshot_unsafe_path")
            changed.append(normalized)
        if not changed or set(changed) != set(self.product_filter.filter_paths(changed)):
            fail("Continuation snapshot carries no product change or generated files",
                 "continuation_snapshot_unsafe_path")
        applied = self._git(destination, ["cherry-pick", "--no-commit", *listed], timeout_seconds=60)
        if not applied.success:
            conflicts = self._git(destination, ["diff", "--name-only", "--diff-filter=U"])
            self._git(destination, ["cherry-pick", "--abort"])
            store.update(task_id, state.workspace_id,
                         dependency_conflicts=sorted(conflicts.stdout.splitlines()) if conflicts.success else [],
                         last_error="continuation_snapshot_conflict")
            fail("continuation_snapshot_conflict", "continuation_snapshot_conflict")
        staged = self._git(destination, ["diff", "--cached", "--quiet"])
        if staged.exit_code != 1:
            fail("Continuation snapshot produced no change on the current base",
                 "continuation_snapshot_conflict")
        committed = self._git(
            destination,
            ["commit", "-m", f"virtuoso(continuation): carry {snapshot[:12]} into attempt {attempt}"],
            timeout_seconds=60,
        )
        resolved = self._git(destination, ["rev-parse", "HEAD"])
        carry_commit = resolved.stdout.strip()
        if not committed.success or not resolved.success or not re.fullmatch(commit_re, carry_commit):
            fail(committed.stderr or "Cannot commit continuation carry",
                 "continuation_composition_failed")
        provenance = {
            "continuation_id": carried["continuation_id"],
            "workspace_id": source.workspace_id,
            "attempt": source_attempt,
            "snapshot_commit": snapshot,
            "base_revision": source_base,
            "validation_id": carried.get("validation_id"),
            "carry_commit": carry_commit,
            "carried_files": sorted(changed),
        }
        return store.update(task_id, state.workspace_id, carried_snapshot=provenance)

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
            path, ["diff", "--name-only", "-z", state.base_revision, "--"]
        )
        numstat = self._git(
            path, ["diff", "--numstat", "-z", state.base_revision, "--"]
        )
        if not status.success or not names.success or not numstat.success:
            error = status.stderr or names.stderr or numstat.stderr or "git diff failed"
            return store.update(
                task_id,
                workspace_id,
                status=WorkspaceStatus.INVALID,
                last_error=error[:1000],
            )
        raw_changed = set(item for item in names.stdout.split("\0") if item)
        raw_changed.update(self._status_paths(status.stdout))
        changed = set(self.product_filter.filter_paths(raw_changed))
        insertions, deletions = self._filtered_numstat(numstat.stdout)
        untracked = self._git(
            path, ["ls-files", "--others", "--exclude-standard", "-z"]
        )
        if not untracked.success:
            return store.update(
                task_id,
                workspace_id,
                status=WorkspaceStatus.INVALID,
                last_error=(untracked.stderr or "git untracked scan failed")[:1000],
            )
        for raw in self.product_filter.filter_paths(
            item for item in untracked.stdout.split("\0") if item
        ):
            insertions += self._untracked_text_insertions(path, raw)
        delta = None
        carry = (state.carried_snapshot or {}).get("carry_commit")
        if state.carried_snapshot is not None:
            delta_names = self._git(
                path, ["diff", "--name-only", "-z", str(carry or ""), "--"]
            ) if carry else None
            if delta_names is None or not delta_names.success:
                return store.update(
                    task_id,
                    workspace_id,
                    status=WorkspaceStatus.INVALID,
                    last_error="continuation carry commit is unavailable",
                )
            raw_delta = set(item for item in delta_names.stdout.split("\0") if item)
            raw_delta.update(self._status_paths(status.stdout))
            delta = sorted(self.product_filter.filter_paths(raw_delta))
        return store.update(
            task_id,
            workspace_id,
            status=WorkspaceStatus.COMPLETED,
            completed_at=_utc_now(),
            changed_files=sorted(changed),
            insertions=insertions,
            deletions=deletions,
            git_status="\0".join(sorted(changed))[:4000],
            last_error=None,
            delta_changed_files=delta,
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
        for raw in self.product_filter.filter_paths(
            item for item in listed.stdout.split("\0") if item
        ):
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
            # Read through a descriptor, no link followed: what is hashed is
            # the worktree's file even if an agent swaps it meanwhile.
            try:
                handle = open_untrusted_file(path, raw)
            except UntrustedFileError as error:
                digest.update(f"<unreadable:{error.code}>".encode("ascii"))
                digest.update(b"\0")
                continue
            with handle:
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
        tracked = run_git(
            self.process_runner,
            [
                "diff",
                "--no-ext-diff",
                "--no-color",
                workspace.base_revision,
                "--",
                ".",
                *self.product_filter.git_exclusion_pathspecs,
            ],
            executable=self.executable,
            actor="git-worktree",
            cwd=path,
            timeout_seconds=60,
            max_stdout_bytes=max_bytes,
            max_stderr_bytes=8192,
        )
        if not tracked.success and tracked.error_type != "output_limit":
            raise WorkspaceError(
                tracked.stderr or "Cannot inspect workspace diff",
                error_type="workspace_invalid",
            )
        parts = [tracked.stdout]
        byte_count = len(tracked.stdout.encode("utf-8", errors="replace"))
        truncated = tracked.error_type == "output_limit"
        untracked = self._git(path, ["ls-files", "--others", "--exclude-standard", "-z"])
        if not untracked.success:
            raise WorkspaceError(
                untracked.stderr or "Cannot inspect untracked files",
                error_type="workspace_invalid",
            )
        for raw in self.product_filter.filter_paths(
            item for item in untracked.stdout.split("\0") if item
        ):
            if truncated:
                break
            candidate = self._contained_workspace_entry(path, raw)
            if candidate is None:
                continue
            # An entry that changes between its checks and its read (an agent
            # still writes the worktree) fails the diff with a fixed code,
            # never an errno or a path.
            try:
                metadata = candidate.lstat()
                target = os.readlink(candidate) if stat.S_ISLNK(metadata.st_mode) else None
            except OSError as error:
                raise _changed_during_read() from error
            if target is not None:
                addition = (
                    f"diff --git a/{raw} b/{raw}\nnew file mode 120000\n"
                    f"--- /dev/null\n+++ b/{raw}\n@@ -0,0 +1 @@\n"
                    f"+{target}\n"
                )
                parts.append(addition)
                byte_count += len(addition.encode("utf-8", errors="replace"))
                truncated = byte_count > max_bytes
                continue
            if not stat.S_ISREG(metadata.st_mode):
                continue
            # Its content goes into the diff (and a reviewer's prompt): read
            # what was checked, never a link swapped in meanwhile.
            try:
                data = read_untrusted_prefix(path, raw, max_bytes=max_bytes)
            except UntrustedFileError as error:
                if error.code in CHANGED_DURING_READ_CODES:
                    raise _changed_during_read() from error
                continue
            if b"\0" in data:
                addition = f"\nBinary file {raw} (untracked, {metadata.st_size} bytes)\n"
                parts.append(addition)
                byte_count += len(addition.encode("utf-8", errors="replace"))
                truncated = byte_count > max_bytes
                continue
            text = data.decode("utf-8", errors="replace").splitlines(keepends=True)
            addition = "".join(
                difflib.unified_diff([], text, fromfile="/dev/null", tofile=f"b/{raw}")
            )
            parts.append(addition)
            byte_count += len(addition.encode("utf-8", errors="replace"))
            truncated = len(data) > max_bytes or byte_count > max_bytes
        encoded = "".join(parts).encode("utf-8", errors="replace")
        truncated = truncated or len(encoded) > max_bytes
        bounded = encoded[:max_bytes].decode("utf-8", errors="replace")
        return WorkspaceDiff(
            workspace.workspace_id,
            bounded,
            list(workspace.changed_files),
            truncated,
            max(byte_count, max_bytes + 1 if truncated else len(encoded)),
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
            dirty = self._git(
                path,
                ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
            )
            if not dirty.success:
                raise WorkspaceError(dirty.stderr or "Cannot inspect snapshot", error_type="snapshot_failed")
            head = self._git(path, ["rev-parse", "HEAD"])
            if not head.success:
                raise WorkspaceError(
                    head.stderr or "Cannot resolve snapshot commit",
                    error_type="snapshot_failed",
                )
            raw_dirty = self._status_paths(dirty.stdout)
            product_dirty = self.product_filter.filter_paths(raw_dirty)
            generated_dirty = tuple(sorted(raw_dirty - set(product_dirty)))
            committed_names = self._git(
                path,
                ["diff", "--name-only", "-z", workspace.base_revision, "HEAD", "--"],
            )
            if not committed_names.success:
                raise WorkspaceError(
                    committed_names.stderr or "Cannot inspect snapshot ancestry",
                    error_type="snapshot_failed",
                )
            committed_raw = tuple(
                item for item in committed_names.stdout.split("\0") if item
            )
            if set(committed_raw) != set(
                self.product_filter.filter_paths(committed_raw)
            ):
                raise WorkspaceError(
                    "Committed generated artifacts cannot enter a product snapshot",
                    error_type="snapshot_contains_generated_artifacts",
                )
            if not product_dirty:
                if workspace.snapshot_commit and head.stdout.strip() == workspace.snapshot_commit:
                    return SnapshotResult(workspace.snapshot_commit, False)
                if committed_raw and head.stdout.strip() != workspace.base_revision:
                    commit = head.stdout.strip()
                    WorkspaceStore(project).update(
                        workspace.task_id,
                        workspace.workspace_id,
                        snapshot_commit=commit,
                    )
                    return SnapshotResult(commit, False)
                # A successful read-only task can legitimately have no product
                # diff. Its current HEAD is still immutable review evidence.
                commit = head.stdout.strip()
                WorkspaceStore(project).update(
                    workspace.task_id,
                    workspace.workspace_id,
                    snapshot_commit=commit,
                )
                return SnapshotResult(commit, False)
            for offset in range(0, len(generated_dirty), 100):
                unstaged = self._git(
                    path,
                    [
                        "reset",
                        "--quiet",
                        "HEAD",
                        "--",
                        *generated_dirty[offset : offset + 100],
                    ],
                )
                if not unstaged.success:
                    raise WorkspaceError(
                        unstaged.stderr or "Cannot exclude generated artifacts",
                        error_type="snapshot_failed",
                    )
            # An agent in the box stages with an object directory that dies
            # with the box, so an index entry it staged can name a blob the
            # common store lacks while git trusts it as up to date. Every
            # tracked file that enters the snapshot is hashed again here
            # from the worktree, its blob written by Virtuoso's git
            # (sparse-checkout bits are kept).
            present = tuple(item for item in product_dirty if os.path.lexists(path / item))
            for offset in range(0, len(present), 100):
                rehashed = self._git(
                    path, ["add", "--renormalize", "--", *present[offset : offset + 100]],
                )
                if not rehashed.success:
                    raise WorkspaceError(
                        rehashed.stderr or "Cannot stage snapshot",
                        error_type="snapshot_failed",
                    )
            for offset in range(0, len(product_dirty), 100):
                staged = self._git(
                    path,
                    ["add", "-A", "--", *product_dirty[offset : offset + 100]],
                )
                if not staged.success:
                    raise WorkspaceError(
                        staged.stderr or "Cannot stage snapshot",
                        error_type="snapshot_failed",
                    )
            staged_names = self._git(
                path, ["diff", "--cached", "--name-only", "-z", "--"]
            )
            staged_raw = tuple(
                item for item in staged_names.stdout.split("\0") if item
            )
            if not staged_names.success or set(staged_raw) != set(
                self.product_filter.filter_paths(staged_raw)
            ):
                raise WorkspaceError(
                    staged_names.stderr or "Generated artifacts reached snapshot staging",
                    error_type="snapshot_contains_generated_artifacts",
                )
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
            [
                "diff", "--name-only", "-z", workspace.base_revision,
                workspace.snapshot_commit, "--",
            ],
        )
        patch = run_git(
            self.process_runner,
            [
                "diff", "--no-ext-diff", "--no-color",
                workspace.base_revision, workspace.snapshot_commit, "--",
            ],
            executable=self.executable,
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
        raw_changed = tuple(item for item in names.stdout.split("\0") if item)
        changed = self.product_filter.filter_paths(raw_changed)
        if set(raw_changed) != set(changed):
            raise WorkspaceError(
                "Snapshot contains generated artifacts",
                error_type="snapshot_contains_generated_artifacts",
            )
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
        return not self.product_filter.filter_paths(self._status_paths(status.stdout))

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
        return run_git(
            self.process_runner,
            arguments,
            executable=self.executable,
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

    def _filtered_numstat(self, output: str) -> Tuple[int, int]:
        insertions = deletions = 0
        records = output.split("\0")
        index = 0
        while index < len(records):
            record = records[index]
            index += 1
            if not record:
                continue
            parts = record.split("\t", 2)
            if len(parts) < 3:
                continue
            path = parts[2]
            if not path:
                # With -z, rename/copy entries place old and new names in the
                # following two NUL-delimited records.
                if index + 1 >= len(records):
                    continue
                old_path, new_path = records[index], records[index + 1]
                index += 2
                path = new_path or old_path
            if not self.product_filter.is_product_path(path):
                continue
            if parts[0].isdigit():
                insertions += int(parts[0])
            if parts[1].isdigit():
                deletions += int(parts[1])
        return insertions, deletions

    def _untracked_text_insertions(self, root: Path, raw: str) -> int:
        candidate = self._contained_workspace_entry(root, raw)
        if candidate is None:
            return 0
        try:
            metadata = candidate.lstat()
            if not stat.S_ISREG(metadata.st_mode):
                return 0
            data = read_untrusted_prefix(root, raw, max_bytes=MAX_UNTRACKED_STAT_BYTES)
        except OSError:  # UntrustedFileError included
            return 0
        bounded = data[:MAX_UNTRACKED_STAT_BYTES]
        if b"\0" in bounded:
            return 0
        return bounded.count(b"\n") + int(bool(bounded) and not bounded.endswith(b"\n"))

    @staticmethod
    def _contained_workspace_entry(root: Path, raw: str) -> Optional[Path]:
        candidate = root / raw
        try:
            candidate.parent.resolve(strict=True).relative_to(root.resolve())
            candidate.lstat()
        except (OSError, ValueError):
            return None
        return candidate

    @staticmethod
    def _repository_lock(common_dir: Path, workspace_id: str) -> FileLock:
        return FileLock(
            common_dir / "virtuoso-worktrees.lock",
            owner=f"worktree:{workspace_id}",
            timeout_seconds=30,
            stale_after_seconds=300,
        )
