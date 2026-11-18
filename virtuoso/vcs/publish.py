"""Git publish implementation with isolated preflight and serialized ref updates."""

import hashlib
import os
import re
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence, Tuple, cast

from virtuoso.core.models import IntegrationWorkspaceState
from virtuoso.git_command import git_executable, run_git
from virtuoso.process import ProcessRunner
from virtuoso.storage.locking import FileLock, LockTimeoutError
from virtuoso.storage.project_store import ProjectBoundaryError
from virtuoso.storage.untrusted import UntrustedFileError, open_untrusted_file

from .base import (
    IntegrationPreparation,
    PlanCompositionResult,
    PlanCompositionSource,
    PublishMergeResult,
    PublishReconciliation,
    PublishTarget,
    PublishVCS,
    CleanupInspection,
    CleanupRemoval,
)


COMMIT = re.compile(r"^[0-9a-f]{40,64}$")
BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,200}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class GitPublishManager(PublishVCS):
    """Owns Git argv and preserves every integration worktree for inspection."""

    def __init__(
        self,
        projects_root: Path,
        integration_root: Path,
        *,
        process_runner: Optional[ProcessRunner] = None,
    ) -> None:
        self.projects_root = Path(projects_root).resolve()
        self.integration_root = Path(integration_root).resolve()
        try:
            self.integration_root.relative_to(self.projects_root)
        except ValueError as error:
            raise ProjectBoundaryError(
                "Integration root must be inside the configured projects root"
            ) from error
        self.process_runner = process_runner or ProcessRunner()
        self.executable = git_executable()

    def resolve_target(
        self,
        repository: Path,
        requested_branch: Optional[str],
        allowed_branches: Sequence[str],
    ) -> PublishTarget:
        repository = self._repository(repository)
        current = self._git(repository, ["symbolic-ref", "--quiet", "--short", "HEAD"])
        if not current.success or not current.stdout.strip():
            raise ValueError("Canonical repository must have an attached branch")
        default = current.stdout.strip()
        branch = (requested_branch or default).strip()
        if not BRANCH.fullmatch(branch) or branch.startswith(("refs/", "origin/", "-")):
            raise ValueError("publish_target_invalid")
        checked = self._git(repository, ["check-ref-format", "--branch", branch])
        if not checked.success:
            raise ValueError("publish_target_invalid")
        allowlist = tuple(allowed_branches) if allowed_branches else (default,)
        if branch not in allowlist:
            raise ValueError("publish_target_not_allowed")
        head = self._branch_head(repository, branch)
        if not head:
            raise ValueError("publish_target_missing")
        return PublishTarget(branch, head)

    def verify_snapshot(
        self, repository: Path, source_branch: str, snapshot_commit: str
    ) -> bool:
        repository = self._repository(repository)
        if not COMMIT.fullmatch(snapshot_commit) or not BRANCH.fullmatch(source_branch):
            return False
        commit = self._git(repository, ["cat-file", "-e", f"{snapshot_commit}^{{commit}}"])
        branch = self._branch_head(repository, source_branch)
        if not commit.success or not branch:
            return False
        ancestor = self._git(
            repository,
            ["merge-base", "--is-ancestor", snapshot_commit, f"refs/heads/{source_branch}"],
        )
        return ancestor.exit_code == 0

    def canonical_is_clean(self, repository: Path) -> bool:
        repository = self._repository(repository)
        result = self._git(
            repository,
            [
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
            ],
        )
        if not result.success:
            raise ValueError("publish_target_invalid")
        return not result.stdout.strip()

    def prepare_integration_workspace(
        self,
        repository: Path,
        integration_root: Path,
        publish_id: str,
        target: PublishTarget,
        source_commit: str,
    ) -> IntegrationPreparation:
        repository = self._repository(repository)
        if not self.verify_snapshot(
            repository, self._source_branch(repository, source_commit), source_commit
        ):
            return IntegrationPreparation(False, reason="publish_source_invalid")
        return self._prepare_commit_workspace(
            repository, integration_root, publish_id, target, source_commit
        )

    def prepare_commit_integration_workspace(
        self,
        repository: Path,
        integration_root: Path,
        publish_id: str,
        target: PublishTarget,
        source_commit: str,
    ) -> IntegrationPreparation:
        repository = self._repository(repository)
        exists = self._git(repository, ["cat-file", "-e", f"{source_commit}^{{commit}}"])
        if not COMMIT.fullmatch(source_commit) or not exists.success:
            return IntegrationPreparation(False, reason="publish_source_invalid")
        return self._prepare_commit_workspace(
            repository, integration_root, publish_id, target, source_commit
        )

    def _prepare_commit_workspace(
        self, repository, integration_root, publish_id, target, source_commit
    ):
        requested_root = Path(integration_root).resolve()
        if requested_root != self.integration_root:
            raise ProjectBoundaryError("Unexpected integration root")
        if not self.canonical_is_clean(repository):
            return IntegrationPreparation(False, reason="publish_target_dirty")
        if self._target_checked_out_elsewhere(repository, target.branch):
            return IntegrationPreparation(
                False, reason="publish_target_checked_out_elsewhere"
            )
        current = self._branch_head(repository, target.branch)
        if current != target.head:
            return IntegrationPreparation(False, reason="publish_target_stale")
        destination = (
            self.integration_root
            / repository.name
            / publish_id
            / f"preflight-{uuid.uuid4().hex[:12]}"
        ).resolve()
        try:
            destination.relative_to(self.integration_root)
        except ValueError as error:
            raise ProjectBoundaryError("Integration path escapes configured root") from error
        _, common = self._discover(repository)
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._repository_lock(common, publish_id):
                created = self._git(
                    repository,
                    ["worktree", "add", "--detach", str(destination), target.head],
                    timeout_seconds=60,
                )
                if not created.success:
                    return IntegrationPreparation(False, reason="integration_workspace_failed")
                merged = self._git(
                    destination,
                    ["merge", "--no-commit", "--no-ff", source_commit],
                    timeout_seconds=120,
                )
        except LockTimeoutError:
            return IntegrationPreparation(False, reason="publish_lock_timeout")

        conflicts_result = self._git(
            destination, ["diff", "--name-only", "--diff-filter=U", "-z"]
        )
        conflicts = sorted(item for item in conflicts_result.stdout.split("\0") if item)
        workspace = IntegrationWorkspaceState(
            publish_id=publish_id,
            path=self._relative(destination),
            target_branch=target.branch,
            target_head=target.head,
            source_commit=source_commit,
            created_at=_utc_now(),
            status="conflicted" if conflicts else "merged",
            conflicts=conflicts,
        )
        summary = self._diff_summary(repository, target.head, source_commit)
        if conflicts:
            return IntegrationPreparation(
                True, workspace=workspace, reason="publish_conflicted", diff_summary=summary
            )
        if not merged.success:
            return IntegrationPreparation(
                False, workspace=workspace, reason="publish_merge_check_failed", diff_summary=summary
            )
        merge_head = self._git(destination, ["rev-parse", "--verify", "MERGE_HEAD"])
        if not merge_head.success or merge_head.stdout.strip() != source_commit:
            return IntegrationPreparation(
                False, workspace=workspace, reason="publish_no_changes", diff_summary=summary
            )
        return IntegrationPreparation(
            True,
            workspace=workspace,
            fingerprint=self.integration_fingerprint(workspace),
            diff_summary=summary,
        )

    def compose_plan_integration(
        self,
        repository: Path,
        integration_root: Path,
        integration_id: str,
        target: PublishTarget,
        sources: Sequence[PlanCompositionSource],
    ) -> PlanCompositionResult:
        repository = self._repository(repository)
        if Path(integration_root).resolve() != self.integration_root:
            raise ProjectBoundaryError("Unexpected integration root")
        if not sources:
            return PlanCompositionResult(False, reason="plan_snapshot_set_empty")
        if not self.canonical_is_clean(repository):
            return PlanCompositionResult(False, reason="publish_target_dirty")
        if self._target_checked_out_elsewhere(repository, target.branch):
            return PlanCompositionResult(
                False, reason="publish_target_checked_out_elsewhere"
            )
        if self._branch_head(repository, target.branch) != target.head:
            return PlanCompositionResult(False, reason="plan_publish_target_stale")
        destination = (
            self.integration_root / repository.name / "plan" / integration_id
            / f"composition-{uuid.uuid4().hex[:12]}"
        ).resolve()
        destination.relative_to(self.integration_root)
        _, common = self._discover(repository)
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._repository_lock(common, integration_id):
                created = self._git(
                    repository,
                    ["worktree", "add", "--detach", str(destination), target.head],
                    timeout_seconds=60,
                )
                if not created.success:
                    return PlanCompositionResult(
                        False, reason="plan_integration_workspace_failed"
                    )
                for source in sources:
                    if not self._verify_snapshot_parent(
                        repository,
                        source.snapshot_commit,
                        source.base_revision,
                        allow_noop=source.allow_noop,
                    ):
                        workspace = self._plan_workspace(
                            integration_id, destination, target, source.snapshot_commit,
                            "failed", (),
                        )
                        return PlanCompositionResult(
                            False, workspace=workspace,
                            reason="plan_snapshot_provenance_invalid",
                        )
                    if source.allow_noop:
                        continue
                    applied = self._git(
                        destination,
                        ["cherry-pick", "--no-commit", source.snapshot_commit],
                        timeout_seconds=120,
                    )
                    conflicts = self._conflicts(destination)
                    if conflicts:
                        workspace = self._plan_workspace(
                            integration_id, destination, target,
                            source.snapshot_commit, "conflicted", conflicts,
                        )
                        return PlanCompositionResult(
                            False, workspace=workspace,
                            reason="plan_integration_conflicted",
                        )
                    if not applied.success:
                        workspace = self._plan_workspace(
                            integration_id, destination, target,
                            source.snapshot_commit, "failed", (),
                        )
                        return PlanCompositionResult(
                            False, workspace=workspace,
                            reason="plan_integration_apply_failed",
                        )
                committed = self._git(
                    destination,
                    [
                        "-c", "user.name=Virtuoso Planner",
                        "-c", "user.email=virtuoso@localhost",
                        "commit", "-m", f"integrate: Virtuoso plan {integration_id}",
                    ],
                    timeout_seconds=60,
                )
                if not committed.success:
                    workspace = self._plan_workspace(
                        integration_id, destination, target,
                        sources[-1].snapshot_commit, "failed", (),
                    )
                    return PlanCompositionResult(
                        False, workspace=workspace,
                        reason="plan_integration_commit_failed",
                    )
                integration_commit = self._git(
                    destination, ["rev-parse", "HEAD"]
                ).stdout.strip()
                parents = self._git(
                    destination, ["show", "-s", "--format=%P", integration_commit]
                )
                if (
                    not COMMIT.fullmatch(integration_commit)
                    or not parents.success
                    or parents.stdout.strip().split() != [target.head]
                ):
                    return PlanCompositionResult(
                        False, reason="plan_integration_provenance_invalid"
                    )
        except LockTimeoutError:
            return PlanCompositionResult(False, reason="publish_lock_timeout")
        workspace = self._plan_workspace(
            integration_id, destination, target, integration_commit, "composed", ()
        )
        return PlanCompositionResult(
            True,
            workspace=workspace,
            integration_commit=integration_commit,
            fingerprint=self.committed_integration_fingerprint(workspace),
            diff_summary=self._diff_summary(repository, target.head, integration_commit),
        )

    def committed_integration_fingerprint(
        self, workspace: IntegrationWorkspaceState
    ) -> str:
        path = self.integration_path(workspace)
        head = self._git(path, ["rev-parse", "HEAD"])
        status = self._git(
            path, ["status", "--porcelain=v1", "-z", "--untracked-files=all"]
        )
        if not head.success or not status.success:
            raise ValueError("integration_workspace_invalid")
        digest = hashlib.sha256()
        digest.update(head.stdout.strip().encode())
        digest.update(b"\0")
        digest.update(status.stdout.encode("utf-8", errors="surrogateescape"))
        return f"sha256:{digest.hexdigest()}"

    def snapshot_diff_summary(
        self, repository, base_revision, snapshot_commit, *, allow_noop=False
    ):
        repository = self._repository(repository)
        if not self._verify_snapshot_parent(
            repository,
            snapshot_commit,
            base_revision,
            allow_noop=allow_noop,
        ):
            raise ValueError("plan_snapshot_provenance_invalid")
        return self._diff_summary(repository, base_revision, snapshot_commit)

    def _verify_snapshot_parent(
        self, repository, snapshot_commit, base_revision, *, allow_noop=False
    ):
        if not COMMIT.fullmatch(snapshot_commit) or not COMMIT.fullmatch(base_revision):
            return False
        exists = self._git(repository, ["cat-file", "-e", f"{snapshot_commit}^{{commit}}"])
        if allow_noop:
            if snapshot_commit != base_revision or not exists.success:
                return False
            snapshot_tree = self._git(
                repository, ["rev-parse", f"{snapshot_commit}^{{tree}}"]
            )
            base_tree = self._git(
                repository, ["rev-parse", f"{base_revision}^{{tree}}"]
            )
            return bool(
                snapshot_tree.success
                and base_tree.success
                and COMMIT.fullmatch(snapshot_tree.stdout.strip())
                and snapshot_tree.stdout.strip() == base_tree.stdout.strip()
            )
        parent = self._git(repository, ["show", "-s", "--format=%P", snapshot_commit])
        return bool(
            exists.success and parent.success
            and parent.stdout.strip().split() == [base_revision]
        )

    def _conflicts(self, path):
        result = self._git(path, ["diff", "--name-only", "--diff-filter=U", "-z"])
        return tuple(sorted(item for item in result.stdout.split("\0") if item))

    def _plan_workspace(
        self, integration_id, destination, target, source_commit, status, conflicts
    ):
        return IntegrationWorkspaceState(
            publish_id=integration_id,
            path=self._relative(destination),
            target_branch=target.branch,
            target_head=target.head,
            source_commit=source_commit,
            created_at=_utc_now(),
            status=status,
            conflicts=list(conflicts),
        )

    def integration_path(self, workspace: IntegrationWorkspaceState) -> Path:
        raw = Path(workspace.path)
        if raw.is_absolute():
            raise ProjectBoundaryError("Absolute integration path is invalid")
        resolved = (self.projects_root / raw).resolve()
        try:
            resolved.relative_to(self.integration_root)
        except ValueError as error:
            raise ProjectBoundaryError("Integration path escapes configured root") from error
        if not resolved.is_dir():
            raise ValueError("integration_workspace_missing")
        return resolved

    def integration_fingerprint(self, workspace: IntegrationWorkspaceState) -> str:
        path = self.integration_path(workspace)
        status = self._git(path, ["status", "--porcelain=v1", "-z", "--untracked-files=all"])
        cached = self._git(path, ["diff", "--cached", "--binary", "--no-color"])
        unstaged = self._git(path, ["diff", "--binary", "--no-color"])
        if not status.success or not cached.success or not unstaged.success:
            raise ValueError("integration_workspace_invalid")
        digest = hashlib.sha256()
        for value in (status.stdout, cached.stdout, unstaged.stdout):
            digest.update(value.encode("utf-8", errors="surrogateescape"))
            digest.update(b"\0")
        untracked = self._git(path, ["ls-files", "--others", "--exclude-standard", "-z"])
        if not untracked.success:
            raise ValueError("integration_workspace_invalid")
        for raw in sorted(item for item in untracked.stdout.split("\0") if item):
            candidate = (path / raw).resolve()
            try:
                candidate.relative_to(path)
            except ValueError as error:
                raise ValueError("integration_workspace_invalid") from error
            digest.update(raw.encode("utf-8", errors="surrogateescape"))
            digest.update(b"\0")
            # Through a descriptor, no link followed: a link is hashed as its
            # target text, a regular file as the content that was checked.
            try:
                metadata = os.lstat(path / raw)
            except OSError:
                metadata = None
            if metadata is not None and stat.S_ISLNK(metadata.st_mode):
                try:
                    digest.update(b"link:" + os.fsencode(os.readlink(path / raw)))
                except OSError:
                    digest.update(b"<unreadable>")
            elif metadata is not None and stat.S_ISREG(metadata.st_mode):
                try:
                    handle = open_untrusted_file(path, raw)
                except UntrustedFileError as error:
                    digest.update(f"<unreadable:{error.code}>".encode("ascii"))
                else:
                    with handle:
                        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                            digest.update(chunk)
            digest.update(b"\0")
        return f"sha256:{digest.hexdigest()}"

    def merge_snapshot(
        self,
        repository: Path,
        workspace: IntegrationWorkspaceState,
        expected_fingerprint: str,
        publish_id: str,
        operator: str,
    ) -> PublishMergeResult:
        repository = self._repository(repository)
        path = self.integration_path(workspace)
        _, common = self._discover(repository)
        try:
            with self._repository_lock(common, publish_id):
                before = self._branch_head(repository, workspace.target_branch)
                if before != workspace.target_head:
                    return PublishMergeResult(
                        False, "publish_target_stale", target_head_before=before
                    )
                if not self.canonical_is_clean(repository):
                    return PublishMergeResult(
                        False, "publish_target_dirty", target_head_before=before
                    )
                if self._target_checked_out_elsewhere(
                    repository, workspace.target_branch
                ):
                    return PublishMergeResult(
                        False,
                        "publish_target_checked_out_elsewhere",
                        target_head_before=before,
                    )
                existing = self._git(path, ["rev-parse", "HEAD"]).stdout.strip()
                subject = self._git(
                    path, ["show", "-s", "--format=%s", existing]
                )
                if (
                    COMMIT.fullmatch(existing or "")
                    and subject.success
                    and publish_id in subject.stdout
                    and self._verify_commit_parents(
                        path,
                        existing,
                        workspace.target_head,
                        workspace.source_commit,
                    )
                ):
                    # before == workspace.target_head was checked above.
                    if not self._advance_target(
                        repository, workspace.target_branch, cast(str, before), existing
                    ):
                        return PublishMergeResult(
                            False,
                            "publish_target_update_failed",
                            merge_commit=existing,
                            target_head_before=before,
                        )
                    return PublishMergeResult(
                        True,
                        merge_commit=existing,
                        target_head_before=before,
                        target_head_after=existing,
                    )
                if self.integration_fingerprint(workspace) != expected_fingerprint:
                    return PublishMergeResult(
                        False, "integration_workspace_dirty", target_head_before=before
                    )
                if not self._verify_merge_state(path, workspace):
                    return PublishMergeResult(
                        False, "integration_workspace_invalid", target_head_before=before
                    )
                message = f"merge: Virtuoso publish {publish_id} by {operator[:128]}"
                committed = self._git(
                    path,
                    [
                        "-c", "user.name=Virtuoso Publisher",
                        "-c", "user.email=virtuoso@localhost",
                        "commit", "-m", message,
                    ],
                    timeout_seconds=60,
                )
                if not committed.success:
                    return PublishMergeResult(
                        False, "publish_merge_commit_failed", target_head_before=before
                    )
                merge_commit = self._git(path, ["rev-parse", "HEAD"]).stdout.strip()
                if not self._verify_commit_parents(
                    path, merge_commit, workspace.target_head, workspace.source_commit
                ):
                    return PublishMergeResult(
                        False, "publish_merge_provenance_invalid", target_head_before=before
                    )
                advanced = self._advance_target(
                    repository, workspace.target_branch, cast(str, before), merge_commit
                )
                if not advanced:
                    return PublishMergeResult(
                        False,
                        "publish_target_update_failed",
                        merge_commit=merge_commit,
                        target_head_before=before,
                    )
                return PublishMergeResult(
                    True,
                    merge_commit=merge_commit,
                    target_head_before=before,
                    target_head_after=merge_commit,
                )
        except LockTimeoutError:
            return PublishMergeResult(False, "publish_lock_timeout")

    def reconcile_merge(
        self,
        repository: Path,
        workspace: IntegrationWorkspaceState,
        publish_id: str,
    ) -> PublishReconciliation:
        repository = self._repository(repository)
        target = self._branch_head(repository, workspace.target_branch)
        try:
            path = self.integration_path(workspace)
        except (ValueError, ProjectBoundaryError):
            return PublishReconciliation("uncertain", target_head=target)
        candidate = self._git(path, ["rev-parse", "HEAD"]).stdout.strip()
        message = self._git(path, ["show", "-s", "--format=%s", candidate])
        exact = (
            COMMIT.fullmatch(candidate or "")
            and message.success
            and publish_id in message.stdout
            and self._verify_commit_parents(
                path, candidate, workspace.target_head, workspace.source_commit
            )
        )
        if exact and target == candidate:
            return PublishReconciliation("published", candidate, target)
        if target == workspace.target_head:
            return PublishReconciliation("not_merged", target_head=target)
        return PublishReconciliation("uncertain", candidate if exact else None, target)

    def inspect_integration_for_cleanup(
        self, repository: Path, workspace: IntegrationWorkspaceState
    ) -> CleanupInspection:
        try:
            repository = self._repository(repository)
            raw = Path(workspace.path)
            if raw.is_absolute():
                return CleanupInspection(False, False, False, reason="cleanup_path_invalid")
            path = (self.projects_root / raw).resolve()
            path.relative_to(self.integration_root)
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
            root, common = self._discover(path)
            _, repository_common = self._discover(repository)
            if root != path or common != repository_common or registered != "(detached)":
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
                workspace.publish_id,
                workspace.status,
                workspace.path,
                workspace.target_head,
                workspace.source_commit,
                head.stdout.strip(),
                status.stdout,
                str(common),
            ):
                digest.update(value.encode("utf-8", errors="replace"))
                digest.update(b"\0")
            return CleanupInspection(
                True,
                True,
                clean,
                fingerprint=f"sha256:{digest.hexdigest()}",
                head=head.stdout.strip(),
                branch=None,
                estimated_bytes=self._estimated_bytes(path),
                reason=None if clean else "cleanup_workspace_dirty",
            )
        except (OSError, ValueError, ProjectBoundaryError):
            return CleanupInspection(False, False, False, reason="cleanup_workspace_invalid")

    def remove_integration_worktree(
        self,
        repository: Path,
        workspace: IntegrationWorkspaceState,
        expected_fingerprint: str,
        plan_id: str,
    ) -> CleanupRemoval:
        repository = self._repository(repository)
        _, common = self._discover(repository)
        try:
            with self._repository_lock(common, plan_id):
                inspected = self.inspect_integration_for_cleanup(repository, workspace)
                if not inspected.exists:
                    return CleanupRemoval(
                        inspected.valid,
                        False,
                        reason=(
                            "cleanup_already_removed"
                            if inspected.valid
                            else inspected.reason
                        ),
                    )
                if not inspected.valid:
                    return CleanupRemoval(False, False, reason=inspected.reason)
                if not inspected.clean:
                    return CleanupRemoval(False, False, reason="cleanup_workspace_dirty")
                if inspected.fingerprint != expected_fingerprint:
                    return CleanupRemoval(False, False, reason="cleanup_plan_stale")
                path = self.integration_path(workspace)
                removed = self._git(
                    repository,
                    ["worktree", "remove", str(path)],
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
            raise ValueError("cleanup_worktree_list_failed")
        selected = None
        branch = None
        detached = False
        for line in [*result.stdout.splitlines(), ""]:
            if line.startswith("worktree "):
                selected = Path(line.removeprefix("worktree ")).resolve()
                branch = None
                detached = False
            elif line.startswith("branch refs/heads/"):
                branch = line.removeprefix("branch refs/heads/")
            elif line == "detached":
                detached = True
            elif not line:
                if selected == expected_path:
                    return "(detached)" if detached else branch
                selected = None
        return None

    @staticmethod
    def _estimated_bytes(root: Path, limit: int = 10000) -> int:
        total = 0
        seen = 0
        for directory, names, files in os.walk(root, followlinks=False):
            for name in [*names, *files]:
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

    def _advance_target(
        self, repository: Path, branch: str, before: str, merge_commit: str
    ) -> bool:
        current = self._git(repository, ["symbolic-ref", "--quiet", "--short", "HEAD"])
        if current.success and current.stdout.strip() == branch:
            advanced = self._git(
                repository, ["merge", "--ff-only", merge_commit], timeout_seconds=60
            )
            return advanced.success and self._branch_head(repository, branch) == merge_commit
        if self._target_checked_out_elsewhere(repository, branch):
            return False
        updated = self._git(
            repository,
            ["update-ref", f"refs/heads/{branch}", merge_commit, before],
        )
        return updated.success and self._branch_head(repository, branch) == merge_commit

    def _target_checked_out_elsewhere(self, repository: Path, branch: str) -> bool:
        result = self._git(repository, ["worktree", "list", "--porcelain"])
        if not result.success:
            raise ValueError("publish_target_invalid")
        selected_path = None
        for line in [*result.stdout.splitlines(), ""]:
            if line.startswith("worktree "):
                selected_path = Path(line.removeprefix("worktree ")).resolve()
            elif line == f"branch refs/heads/{branch}":
                if selected_path is not None and selected_path != repository:
                    return True
            elif not line:
                selected_path = None
        return False

    def _verify_merge_state(
        self, path: Path, workspace: IntegrationWorkspaceState
    ) -> bool:
        head = self._git(path, ["rev-parse", "HEAD"])
        merge_head = self._git(path, ["rev-parse", "--verify", "MERGE_HEAD"])
        conflicts = self._git(path, ["diff", "--name-only", "--diff-filter=U"])
        return bool(
            head.success
            and head.stdout.strip() == workspace.target_head
            and merge_head.success
            and merge_head.stdout.strip() == workspace.source_commit
            and conflicts.success
            and not conflicts.stdout.strip()
        )

    def _verify_commit_parents(
        self, path: Path, commit: str, first: str, second: str
    ) -> bool:
        parents = self._git(path, ["show", "-s", "--format=%P", commit])
        return parents.success and parents.stdout.strip().split() == [first, second]

    def _diff_summary(self, repository: Path, target: str, source: str):
        result = self._git(repository, ["diff", "--numstat", target, source, "--"])
        if not result.success:
            return {
                "changed_files": [],
                "insertions": 0,
                "deletions": 0,
                "relationship": self._relationship(repository, target, source),
            }
        files = []
        insertions = deletions = 0
        for line in result.stdout.splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            files.append(parts[2])
            if parts[0].isdigit():
                insertions += int(parts[0])
            if parts[1].isdigit():
                deletions += int(parts[1])
        return {
            "changed_files": sorted(files),
            "insertions": insertions,
            "deletions": deletions,
            "relationship": self._relationship(repository, target, source),
        }

    def _relationship(self, repository: Path, target: str, source: str) -> str:
        source_is_ancestor = self._git(
            repository, ["merge-base", "--is-ancestor", source, target]
        ).exit_code == 0
        target_is_ancestor = self._git(
            repository, ["merge-base", "--is-ancestor", target, source]
        ).exit_code == 0
        if source_is_ancestor and target_is_ancestor:
            return "identical"
        if source_is_ancestor:
            return "source_ancestor"
        if target_is_ancestor:
            return "target_ancestor"
        return "diverged"

    def _source_branch(self, repository: Path, commit: str) -> str:
        result = self._git(
            repository,
            ["for-each-ref", "--format=%(refname:short)", "--contains", commit, "refs/heads"],
        )
        branches = [item for item in result.stdout.splitlines() if item]
        if not branches:
            return ""
        return branches[0]

    def _branch_head(self, repository: Path, branch: str) -> Optional[str]:
        result = self._git(
            repository, ["rev-parse", "--verify", f"refs/heads/{branch}"]
        )
        value = result.stdout.strip()
        return value if result.success and COMMIT.fullmatch(value) else None

    def _repository(self, repository: Path) -> Path:
        resolved = Path(repository).resolve()
        try:
            resolved.relative_to(self.projects_root)
        except ValueError as error:
            raise ProjectBoundaryError("Publish repository escapes projects root") from error
        root, _ = self._discover(resolved)
        if root != resolved:
            raise ValueError("publish_target_invalid")
        return resolved

    def _discover(self, path: Path) -> Tuple[Path, Path]:
        root = self._git(path, ["rev-parse", "--show-toplevel"])
        common = self._git(path, ["rev-parse", "--git-common-dir"])
        if not root.success or not common.success:
            raise ValueError("publish_target_invalid")
        root_path = Path(root.stdout.strip()).resolve()
        raw_common = Path(common.stdout.strip())
        common_path = raw_common.resolve() if raw_common.is_absolute() else (path / raw_common).resolve()
        return root_path, common_path

    def _relative(self, path: Path) -> str:
        try:
            return Path(path).resolve().relative_to(self.projects_root).as_posix()
        except ValueError as error:
            raise ProjectBoundaryError("Integration path escapes projects root") from error

    def _git(self, cwd: Path, arguments: Sequence[str], *, timeout_seconds: float = 30):
        return run_git(
            self.process_runner,
            arguments,
            executable=self.executable,
            actor="git-publish",
            cwd=Path(cwd).resolve(),
            timeout_seconds=timeout_seconds,
        )

    @staticmethod
    def _repository_lock(common_dir: Path, publish_id: str) -> FileLock:
        return FileLock(
            common_dir / "virtuoso-worktrees.lock",
            owner=f"publish:{publish_id}",
            timeout_seconds=30,
            stale_after_seconds=300,
        )
