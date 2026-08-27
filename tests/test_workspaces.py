import subprocess
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path

from virtuoso.core.models import WorkspaceStatus
from virtuoso.core.product_changes import ProductArtifactFilter
from virtuoso.core.workspaces import WorkspaceError
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.vcs.worktree import GitWorktreeManager


def git(cwd: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr or completed.stdout)
    return completed.stdout.strip()


class GitWorktreeManagerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        (self.project.project_path / ".gitignore").write_text(
            ".ai/\n", encoding="utf-8"
        )
        (self.project.project_path / "file.txt").write_text(
            "original\n", encoding="utf-8"
        )
        git(self.project.project_path, "init")
        git(self.project.project_path, "config", "user.name", "Virtuoso Test")
        git(
            self.project.project_path,
            "config",
            "user.email",
            "virtuoso@example.invalid",
        )
        git(self.project.project_path, "add", ".gitignore", "file.txt")
        git(self.project.project_path, "commit", "-m", "initial")
        # Coordination state may be versioned, but it must not be checked out as
        # an independent source of truth inside task worktrees.
        self.project.context_path.write_text(
            self.project.default_context(), encoding="utf-8"
        )
        git(self.project.project_path, "add", "-f", ".ai/CONTEXT.md")
        git(self.project.project_path, "commit", "-m", "track coordination context")
        self.base = git(self.project.project_path, "rev-parse", "HEAD")
        self.worktree_root = self.projects / ".virtuoso" / "worktrees"
        self.manager = GitWorktreeManager(self.projects, self.worktree_root)
        self.tasks = TaskStore(self.project)

    def tearDown(self):
        self.temporary.cleanup()

    def task(self, description="work"):
        return self.tasks.create_task(description, agent="fake")

    def test_create_workspace_records_branch_base_and_preserves_canonical(self):
        task = self.task()

        workspace = self.manager.create_workspace(
            self.project, task.state.id, 1, owner_supervisor_id="owner"
        )

        path = self.manager.workspace_path(workspace)
        self.assertEqual(workspace.status, WorkspaceStatus.READY)
        self.assertEqual(workspace.base_revision, self.base)
        self.assertTrue(path.is_dir())
        self.assertEqual(git(path, "branch", "--show-current"), workspace.branch)
        self.assertIn(
            workspace.branch,
            git(self.project.project_path, "branch", "--list", workspace.branch),
        )
        self.assertEqual(
            (self.project.project_path / "file.txt").read_text(encoding="utf-8"),
            "original\n",
        )
        self.assertTrue((self.project.project_path / ".ai" / "CONTEXT.md").exists())
        self.assertFalse((path / ".ai").exists())
        self.assertEqual(git(path, "status", "--porcelain"), "")
        persisted = WorkspaceStore(self.project).get(
            task.state.id, workspace.workspace_id
        )
        self.assertEqual(persisted.owner_supervisor_id, "owner")

    def test_two_worktrees_are_isolated_from_each_other_and_canonical(self):
        first = self.manager.create_workspace(self.project, self.task("a").state.id, 1)
        second = self.manager.create_workspace(self.project, self.task("b").state.id, 1)
        first_path = self.manager.workspace_path(first)
        second_path = self.manager.workspace_path(second)

        (first_path / "file.txt").write_text("A\n", encoding="utf-8")
        (second_path / "file.txt").write_text("B\n", encoding="utf-8")

        self.assertEqual((first_path / "file.txt").read_text(), "A\n")
        self.assertEqual((second_path / "file.txt").read_text(), "B\n")
        self.assertEqual(
            (self.project.project_path / "file.txt").read_text(), "original\n"
        )

    def test_dirty_user_code_blocks_without_losing_changes(self):
        task = self.task()
        source = self.project.project_path / "file.txt"
        source.write_text("user change\n", encoding="utf-8")

        with self.assertRaises(WorkspaceError) as captured:
            self.manager.create_workspace(self.project, task.state.id, 1)

        self.assertEqual(captured.exception.error_type, "workspace_dirty_repository")
        self.assertEqual(source.read_text(encoding="utf-8"), "user change\n")
        records, issues = WorkspaceStore(self.project).scan(task.state.id)
        self.assertFalse(issues)
        self.assertEqual(records[0].status, WorkspaceStatus.INVALID)

    def test_non_git_project_is_controlled_and_agent_workspace_is_not_created(self):
        other = ProjectStore.from_name(self.projects, "plain")
        task = TaskStore(other).create_task("work", agent="fake")

        with self.assertRaises(WorkspaceError) as captured:
            self.manager.create_workspace(other, task.state.id, 1)

        self.assertEqual(
            captured.exception.error_type, "workspace_non_git_repository"
        )
        records, _ = WorkspaceStore(other).scan(task.state.id)
        self.assertEqual(records[0].status, WorkspaceStatus.INVALID)

    def test_validation_rejects_absolute_and_symlink_escape_metadata(self):
        workspace = self.manager.create_workspace(
            self.project, self.task().state.id, 1
        )
        with self.assertRaises(WorkspaceError):
            self.manager.validate_workspace(
                self.project, replace(workspace, path=str(self.root / "absolute"))
            )

        outside = self.root / "outside"
        outside.mkdir()
        link = self.worktree_root / "escape"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(outside, target_is_directory=True)
        relative_link = link.relative_to(self.projects).as_posix()
        with self.assertRaises(WorkspaceError):
            self.manager.validate_workspace(
                self.project, replace(workspace, path=relative_link)
            )

    def test_create_rejects_user_controlled_task_path_components(self):
        with self.assertRaises(WorkspaceError) as captured:
            self.manager.create_workspace(self.project, "../escape", 1)

        self.assertEqual(captured.exception.error_type, "workspace_invalid")

    def test_completion_collects_status_and_numstat_without_cleanup(self):
        task = self.task()
        workspace = self.manager.create_workspace(self.project, task.state.id, 1)
        path = self.manager.workspace_path(workspace)
        (path / "file.txt").write_text("changed\nsecond\n", encoding="utf-8")
        (path / "new.txt").write_text("new\n", encoding="utf-8")

        completed = self.manager.complete_workspace(
            self.project, task.state.id, workspace.workspace_id
        )

        self.assertEqual(completed.status, WorkspaceStatus.COMPLETED)
        self.assertIn("file.txt", completed.changed_files)
        self.assertIn("new.txt", completed.changed_files)
        self.assertGreaterEqual(completed.insertions, 2)
        self.assertGreaterEqual(completed.deletions, 1)
        self.assertTrue(path.exists())
        self.assertTrue(git(self.project.project_path, "branch", "--list", workspace.branch))

    def test_product_artifact_filter_excludes_python_runtime_outputs(self):
        policy = ProductArtifactFilter()

        self.assertFalse(policy.is_product_path("__pycache__/module.cpython-310.pyc"))
        self.assertFalse(policy.is_product_path("pkg/__pycache__/module.pyc"))
        self.assertFalse(policy.is_product_path("module.pyc"))
        self.assertFalse(policy.is_product_path("module.pyo"))
        self.assertTrue(policy.is_product_path("module.py"))

    def test_generated_and_product_changes_use_only_product_accounting(self):
        task = self.task()
        workspace = self.manager.create_workspace(self.project, task.state.id, 1)
        path = self.manager.workspace_path(workspace)
        (path / "calculator.py").write_text("def add(a, b):\n    return a + b\n")
        cache = path / "__pycache__"
        cache.mkdir()
        (cache / "calculator.cpython-310.pyc").write_bytes(b"\x00runtime")
        (path / "standalone.pyc").write_bytes(b"\x00runtime")

        completed = self.manager.complete_workspace(
            self.project, task.state.id, workspace.workspace_id
        )

        self.assertEqual(completed.changed_files, ["calculator.py"])
        self.assertEqual(completed.insertions, 2)
        self.assertEqual(completed.deletions, 0)

    def test_new_calculator_files_count_insertions_and_deletion_counts_lines(self):
        task = self.task()
        workspace = self.manager.create_workspace(self.project, task.state.id, 1)
        path = self.manager.workspace_path(workspace)
        (path / "calculator.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8"
        )
        (path / "test_calculator.py").write_text(
            "import unittest\n\nclass Tests(unittest.TestCase):\n    pass\n",
            encoding="utf-8",
        )
        (path / "file.txt").unlink()

        completed = self.manager.complete_workspace(
            self.project, task.state.id, workspace.workspace_id
        )

        self.assertEqual(
            set(completed.changed_files),
            {"calculator.py", "test_calculator.py", "file.txt"},
        )
        self.assertEqual(completed.insertions, 6)
        self.assertEqual(completed.deletions, 1)

    def test_binary_and_large_untracked_stats_are_bounded(self):
        task = self.task()
        workspace = self.manager.create_workspace(self.project, task.state.id, 1)
        path = self.manager.workspace_path(workspace)
        (path / "binary.bin").write_bytes(b"\x00" + b"x" * (2 * 1024 * 1024))
        (path / "large.txt").write_bytes(b"line\n" * 400000)

        completed = self.manager.complete_workspace(
            self.project, task.state.id, workspace.workspace_id
        )
        diff = self.manager.inspect_diff(self.project, completed, 512)

        self.assertEqual(completed.changed_files, ["binary.bin", "large.txt"])
        self.assertGreater(completed.insertions, 0)
        self.assertLessEqual(completed.insertions, 1024 * 1024)
        self.assertTrue(diff.truncated)
        self.assertLessEqual(len(diff.patch.encode("utf-8")), 512)

    def test_symlink_escape_is_rejected_without_reading_external_content(self):
        task = self.task()
        workspace = self.manager.create_workspace(self.project, task.state.id, 1)
        path = self.manager.workspace_path(workspace)
        outside = self.root / "outside-secret.txt"
        outside.write_text("must-not-be-read", encoding="utf-8")
        (path / "escape.txt").symlink_to(outside)
        completed = self.manager.complete_workspace(
            self.project, task.state.id, workspace.workspace_id
        )

        self.assertEqual(completed.changed_files, ["escape.txt"])
        self.assertEqual(completed.insertions, 0)
        with self.assertRaisesRegex(WorkspaceError, "escapes root"):
            self.manager.fingerprint_workspace(self.project, completed)

    def test_snapshot_excludes_generated_artifacts_and_product_cleanliness_ignores_them(self):
        task = self.task()
        workspace = self.manager.create_workspace(self.project, task.state.id, 1)
        path = self.manager.workspace_path(workspace)
        (path / "calculator.py").write_text("value = 1\n", encoding="utf-8")
        cache = path / "__pycache__"
        cache.mkdir()
        (cache / "calculator.cpython-310.pyc").write_bytes(b"runtime")
        completed = self.manager.complete_workspace(
            self.project, task.state.id, workspace.workspace_id
        )

        snapshot = self.manager.snapshot_workspace(self.project, completed)

        names = git(path, "diff-tree", "--no-commit-id", "--name-only", "-r", snapshot.commit)
        self.assertEqual(names.splitlines(), ["calculator.py"])
        self.assertTrue((cache / "calculator.cpython-310.pyc").exists())
        persisted = WorkspaceStore(self.project).get(task.state.id, workspace.workspace_id)
        self.assertTrue(self.manager.workspace_is_clean(self.project, persisted))

    def test_concurrent_worktree_adds_are_serialized_and_distinct(self):
        task_ids = [self.task(str(index)).state.id for index in range(4)]
        results = []
        errors = []
        guard = threading.Lock()

        def create(task_id):
            try:
                state = self.manager.create_workspace(self.project, task_id, 1)
                with guard:
                    results.append(state)
            except Exception as error:
                with guard:
                    errors.append(error)

        threads = [threading.Thread(target=create, args=(item,)) for item in task_ids]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertFalse(errors)
        self.assertEqual(len(results), 4)
        self.assertEqual(len({item.path for item in results}), 4)
        self.assertEqual(len({item.branch for item in results}), 4)

    def test_corrupt_workspace_record_is_visible_and_never_rewritten(self):
        task = self.task()
        root = self.project.tasks_dir / task.state.id / "workspaces"
        root.mkdir(parents=True, exist_ok=True)
        path = root / ("workspace_" + "a" * 32 + ".json")
        original = "{broken workspace"
        path.write_text(original, encoding="utf-8")

        records, issues = WorkspaceStore(self.project).scan(task.state.id)

        self.assertEqual(records, [])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].record_type, "workspace_state")
        self.assertEqual(path.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()
