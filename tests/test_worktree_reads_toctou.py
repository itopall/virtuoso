"""Worktree fingerprint, diff and line-count reads, and the integration
fingerprint, read the file they checked: a file an agent swaps for a link
(or a FIFO) after the check never leaks the link target and never hangs."""

import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from virtuoso.core.workspaces import WorkspaceError
from virtuoso.storage import untrusted
from virtuoso.storage.project_store import ProjectStore
from virtuoso.vcs.worktree import WORKSPACE_CHANGED_DURING_READ, GitWorktreeManager

SECRET = "OPERATOR-SECRET-LINE"


def git(repository, *arguments):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
    return subprocess.run(
        ["git", "-C", str(repository), *arguments], env=environment, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ).stdout.strip()


def run_bounded(function, seconds=10):
    outcome = {}

    def target():
        try:
            outcome["value"] = function()
        except BaseException as error:  # noqa: BLE001 - reported to the test
            outcome["error"] = error

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(timeout=seconds)
    if worker.is_alive():
        raise AssertionError("the read blocked")
    return outcome


class WorktreeReadSwapTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.secret = self.base / "secret.txt"
        self.secret.write_text(f"{SECRET}\n{SECRET}\n", encoding="utf-8")
        projects = self.base / "projects"
        self.project = ProjectStore.from_name(projects, "demo")
        path = self.project.project_path
        (path / ".gitignore").write_text(".ai/\n", encoding="utf-8")
        (path / "source.txt").write_text("canonical\n", encoding="utf-8")
        git(path, "init", "-q")
        git(path, "config", "user.name", "T")
        git(path, "config", "user.email", "t@example.invalid")
        git(path, "add", ".gitignore", "source.txt")
        git(path, "commit", "-q", "-m", "initial")
        self.manager = GitWorktreeManager(projects, projects / ".virtuoso" / "worktrees")
        self.workspace = self.manager.create_workspace(self.project, "task_swap", 1)
        self.path = self.manager.workspace_path(self.workspace)
        (self.path / "new.txt").write_text("agent line\n", encoding="utf-8")

    def swap_before_open(self, replacement):
        """Patch the reader so new.txt is replaced right after its checks."""
        real_open = os.open

        def swapping_open(path, flags, *args, **kwargs):
            if path == "new.txt" and kwargs.get("dir_fd") is not None \
                    and not flags & os.O_DIRECTORY:
                target = self.path / "new.txt"
                if target.exists() or target.is_symlink():
                    target.unlink()
                replacement(target)
            return real_open(path, flags, *args, **kwargs)

        return mock.patch.object(untrusted.os, "open", side_effect=swapping_open)

    def link_to_secret(self, target):
        target.symlink_to(self.secret)

    def fifo(self, target):
        os.mkfifo(target)

    def test_diff_never_carries_a_swapped_link_target(self):
        with self.swap_before_open(self.link_to_secret):
            outcome = run_bounded(lambda: self.manager.inspect_diff(self.project, self.workspace, 65536))
        error = outcome.get("error")
        self.assertIsInstance(error, WorkspaceError)
        self.assertEqual(str(error), WORKSPACE_CHANGED_DURING_READ)
        self.assertNotIn(SECRET, repr(outcome))

    def test_diff_does_not_hang_on_a_swapped_fifo(self):
        with self.swap_before_open(self.fifo):
            outcome = run_bounded(lambda: self.manager.inspect_diff(self.project, self.workspace, 65536))
        self.assertIsInstance(outcome.get("error"), WorkspaceError)

    def test_unswapped_diff_still_shows_the_new_file(self):
        diff = self.manager.inspect_diff(self.project, self.workspace, 65536)
        self.assertIn("+agent line", diff.patch)

    def test_fingerprint_does_not_hash_a_swapped_link_target_or_hang(self):
        baseline = self.manager.fingerprint_workspace(self.project, self.workspace)
        with self.swap_before_open(self.fifo):
            outcome = run_bounded(lambda: self.manager.fingerprint_workspace(self.project, self.workspace))
        self.assertNotIn("error", outcome)
        self.assertNotEqual(outcome["value"], baseline)
        (self.path / "new.txt").unlink()
        (self.path / "new.txt").write_text("agent line\n", encoding="utf-8")
        with self.swap_before_open(self.link_to_secret):
            swapped = self.manager.fingerprint_workspace(self.project, self.workspace)
        (self.path / "new.txt").unlink()
        (self.path / "new.txt").write_text(self.secret.read_text(encoding="utf-8"), encoding="utf-8")
        with_secret_content = self.manager.fingerprint_workspace(self.project, self.workspace)
        self.assertNotEqual(swapped, with_secret_content, "the link target was hashed")

    def test_line_count_never_counts_a_swapped_link_target(self):
        self.assertEqual(self.manager._untracked_text_insertions(self.path, "new.txt"), 1)
        with self.swap_before_open(self.link_to_secret):
            count = self.manager._untracked_text_insertions(self.path, "new.txt")
        self.assertEqual(count, 0)

    def test_integration_fingerprint_does_not_hang_on_a_swapped_fifo(self):
        from virtuoso.vcs.publish import GitPublishManager

        projects = self.project.project_path.parent
        manager = GitPublishManager(projects, projects / ".virtuoso" / "integration")
        with mock.patch.object(GitPublishManager, "integration_path", return_value=self.path):
            baseline = manager.integration_fingerprint(mock.Mock())
            with self.swap_before_open(self.fifo):
                outcome = run_bounded(lambda: manager.integration_fingerprint(mock.Mock()))
        self.assertNotIn("error", outcome)
        self.assertTrue(outcome["value"].startswith("sha256:"))
        self.assertNotEqual(outcome["value"], baseline)


if __name__ == "__main__":
    unittest.main()
