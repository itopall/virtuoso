"""Git in the agent box: in a linked task worktree the agent can read and
stage, but moves no ref and writes no repository metadata; its objects stay
in the box, and Virtuoso's snapshot hashes everything again
(virtuoso/agent_box.py worktree_git_binds, GitWorktreeManager)."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from env_guards import require_bwrap

from virtuoso.agent_box import (
    NETWORK_NONE,
    AgentBoxPolicy,
    AgentBoxUnavailable,
    BoxAvailability,
    box_environment,
    bwrap_argv,
    linked_worktree_git,
)
from virtuoso.storage.project_store import ProjectStore
from virtuoso.vcs.worktree import GitWorktreeManager


def git(repository, *arguments, check=True):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
    return subprocess.run(["git", "-C", str(repository), *arguments], env=environment, check=check,
                          capture_output=True, text=True).stdout.strip()


class GitBoxCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        path = self.project.project_path
        (path / ".gitignore").write_text(".ai/\n")
        (path / "a.txt").write_text("one\n")
        git(path, "init", "-q", "-b", "main")
        git(path, "config", "user.name", "T")
        git(path, "config", "user.email", "t@example.invalid")
        git(path, "add", ".gitignore", "a.txt")
        git(path, "commit", "-q", "-m", "init")
        self.manager = GitWorktreeManager(self.projects, self.projects / ".virtuoso" / "worktrees")
        self.workspace = self.manager.create_workspace(self.project, "task_git", 1)
        self.path = Path(self.manager.workspace_path(self.workspace)).resolve()
        self.common = (path / ".git").resolve()


class LinkVerificationTests(GitBoxCase):
    def test_a_real_task_worktree_is_trusted(self):
        common, admin = linked_worktree_git(self.path, self.projects)
        self.assertEqual(common, self.common)
        self.assertEqual(admin.parent, self.common / "worktrees")

    def test_a_rewritten_git_file_is_refused(self):
        other = ProjectStore.from_name(self.projects, "other").project_path
        git(other, "init", "-q")
        (self.path / ".git").write_text(f"gitdir: {other}/.git\n")
        with self.assertRaises(AgentBoxUnavailable):
            linked_worktree_git(self.path, self.projects)

    def test_an_admin_directory_that_points_elsewhere_is_refused(self):
        _, admin = linked_worktree_git(self.path, self.projects)
        (admin / "gitdir").write_text(f"{self.root}/elsewhere/.git\n")
        with self.assertRaises(AgentBoxUnavailable):
            linked_worktree_git(self.path, self.projects)

    def test_a_repository_outside_the_projects_root_is_refused(self):
        with self.assertRaises(AgentBoxUnavailable):
            linked_worktree_git(self.path, self.root / "somewhere-else")

    def test_pointer_without_gitdir_prefix(self):
        (self.path / ".git").write_text("invalid git link format\n")
        with self.assertRaises(AgentBoxUnavailable):
            linked_worktree_git(self.path, self.projects)

    def test_commondir_mismatch(self):
        _, admin = linked_worktree_git(self.path, self.projects)
        (admin / "commondir").write_text(f"{self.root}/wrong-common\n")
        with self.assertRaises(AgentBoxUnavailable):
            linked_worktree_git(self.path, self.projects)

    def test_read_line_edge_cases(self):
        from virtuoso.agent_box import _read_line

        self.assertIsNone(_read_line(self.path / "non-existent-file"))
        sym = self.path / "sym"
        sym.symlink_to(self.path / "a.txt")
        self.assertIsNone(_read_line(sym))
        self.assertIsNone(_read_line(self.path))
        bad_utf8 = self.path / "bad.txt"
        bad_utf8.write_bytes(b"\xff\xfe\x00\xd8")
        self.assertIsNone(_read_line(bad_utf8))


@require_bwrap
class RealGitInTheBoxTests(GitBoxCase):
    def run_boxed(self, script, *, git_writable=True, read_only=False):
        policy = AgentBoxPolicy("required", projects_root=self.projects, network=NETWORK_NONE,
                                host_home=self.root / "host-home",
                                probe=lambda network: BoxAvailability(True))
        spec = policy.box_for(None, self.path, read_only=read_only, git_writable=git_writable)
        environment = box_environment(spec, {"PATH": "/usr/bin:/bin", "HOME": "/tmp/home",
                                             "GIT_CONFIG_NOSYSTEM": "1"})
        return subprocess.run(bwrap_argv(spec, ["/bin/sh", "-c", script]), env=environment,
                              capture_output=True, text=True, timeout=60)

    def loose_objects(self):
        return sorted(str(p) for p in (self.common / "objects").rglob("*") if p.is_file()
                      and p.parent.name != "pack" and p.parent.name != "info")

    def test_the_agent_stages_but_moves_no_ref_and_leaves_no_object(self):
        before_objects = self.loose_objects()
        head = git(self.path, "rev-parse", "HEAD")
        branches = git(self.project.project_path, "branch", "--list")
        config = (self.common / "config").read_text()
        result = self.run_boxed(
            "git status --short >/dev/null && echo STATUS-OK; "
            "echo two > a.txt; echo new > b.txt; git add a.txt b.txt && echo ADD-OK; "
            "git commit -q -m boxed 2>/dev/null && echo COMMIT-OK; "
            "git branch evil 2>/dev/null && echo BRANCH-OK; "
            "git config core.hooksPath /tmp 2>/dev/null && echo CONFIG-OK; "
            "git update-ref refs/heads/main HEAD~0 2>/dev/null && echo REF-OK; true"
        )
        self.assertIn("STATUS-OK", result.stdout, result.stderr)
        self.assertIn("ADD-OK", result.stdout, result.stderr)
        for forbidden in ("COMMIT-OK", "BRANCH-OK", "CONFIG-OK", "REF-OK"):
            self.assertNotIn(forbidden, result.stdout)
        self.assertEqual(git(self.path, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.project.project_path, "branch", "--list"), branches)
        self.assertEqual((self.common / "config").read_text(), config)
        self.assertEqual(self.loose_objects(), before_objects, "the agent's objects reached the host")

    def test_virtuoso_snapshot_rehashes_what_the_agent_staged(self):
        # Files older than the index the agent writes: git trusts those index
        # entries as up to date (no racy-clean re-hash), so only Virtuoso's
        # own re-hash keeps the agent's box-only blobs out of the snapshot.
        staged = self.run_boxed(
            "echo two > a.txt; echo new > b.txt; touch -d '2001-01-01' a.txt b.txt; "
            "git add a.txt b.txt && echo ADD-OK"
        )
        self.assertIn("ADD-OK", staged.stdout, staged.stderr)
        run_id = "run_test"
        self.manager.mark_in_use(self.project, "task_git", self.workspace.workspace_id, run_id)
        completed = self.manager.complete_workspace(self.project, "task_git", self.workspace.workspace_id)
        snapshot = self.manager.snapshot_workspace(self.project, completed)
        self.assertEqual(git(self.path, "show", f"{snapshot.commit}:a.txt"), "two")
        self.assertEqual(git(self.path, "show", f"{snapshot.commit}:b.txt"), "new")
        fsck = subprocess.run(["git", "-C", str(self.path), "fsck", "--full"], capture_output=True, text=True)
        self.assertEqual(fsck.returncode, 0, fsck.stderr)

    def test_read_only_and_tool_runs_cannot_stage(self):
        result = self.run_boxed("echo two > a.txt 2>/dev/null; git add a.txt 2>/dev/null && echo ADD-OK; true",
                                git_writable=False)
        self.assertNotIn("ADD-OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
