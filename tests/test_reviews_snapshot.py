import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from fakes import FakeAdapter
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.models import ExecutionResult, ReviewStatus, TaskStatus
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.validation import ValidationPipeline, ValidationProfile
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.review_store import InvalidReviewTransition, ReviewStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.validation_store import ValidationStore
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.vcs.worktree import GitWorktreeManager


def git(cwd, *args):
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


class WritingAdapter:
    def __init__(self):
        self.paths = []

    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        path = Path(execution_path)
        self.paths.append(path)
        (path / f"attempt-{len(self.paths)}.txt").write_text("review me\n")
        return ExecutionResult(True, "writer", 0, stdout="done")


class ReviewSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        (self.project.project_path / ".gitignore").write_text(".ai/\n")
        (self.project.project_path / "tracked.txt").write_text("original\n")
        (self.project.project_path / "delete.txt").write_text("delete\n")
        git(self.project.project_path, "init")
        git(self.project.project_path, "config", "user.name", "Virtuoso Test")
        git(self.project.project_path, "config", "user.email", "virtuoso@example.invalid")
        git(self.project.project_path, "add", ".")
        git(self.project.project_path, "commit", "-m", "initial")
        self.main_head = git(self.project.project_path, "rev-parse", "HEAD")
        self.manager = GitWorktreeManager(
            self.projects, self.projects / ".virtuoso" / "worktrees"
        )
        profile_path = self.root / "validation.json"
        profile_path.write_text(json.dumps({"profiles": {"default": {"checks": [
            {"name": "pass", "command": [sys.executable, "-c", "print('validated')"], "timeout_seconds": 5, "required": True, "working_directory": "task_workspace"}
        ]}}}))
        definition = AgentDefinition("writer", "tests.fakes:FakeAdapter", "Writer", True, "fake", 5)
        registry = AgentRegistry([definition], default_agent="writer")
        self.adapter = WritingAdapter()
        registry.register_instance(definition, self.adapter)
        self.service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
            workspace_mode="worktree",
            workspace_manager=self.manager,
            validation_pipeline=ValidationPipeline(
                ValidationProfile.from_file(profile_path), self.manager
            ),
            event_outbox_retry_seconds=0,
            max_diff_bytes=600,
        )

    def tearDown(self):
        self.temp.cleanup()

    def execute(self):
        submission = self.service.submit_task("change", project_name="demo")
        outcome = self.service.execute_task("demo", submission.task_id)
        self.assertTrue(outcome.success)
        return submission, self.service.get_task("demo", submission.task_id)

    def test_accept_requires_snapshot_is_idempotent_and_main_is_immutable(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        review = detail.reviews[0]
        self.assertEqual(review.status, ReviewStatus.PENDING)
        with self.assertRaises(InvalidReviewTransition):
            self.service.review_task("demo", submission.task_id, "accepted")

        first = self.service.snapshot_workspace("demo", workspace.workspace_id)
        second = self.service.snapshot_workspace("demo", workspace.workspace_id)
        accepted = self.service.review_task("demo", submission.task_id, "accepted")

        self.assertTrue(first.created)
        self.assertFalse(second.created)
        self.assertEqual(first.commit, second.commit)
        self.assertEqual(accepted.status, ReviewStatus.ACCEPTED)
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.main_head)
        self.assertEqual(git(self.adapter.paths[0], "rev-parse", "HEAD"), first.commit)
        records, _ = OutboxStore(self.project).scan()
        accepted_events = [item for item in records if item.event_name == "review.accepted"]
        self.assertEqual(len(accepted_events), 1)
        self.assertEqual(accepted_events[0].delivery_status, "delivered")
        audit = [item for item in read_audit_log(self.project.log_path) if item.get("event_id") == accepted.event_id]
        self.assertEqual(len(audit), 1)

    def test_validation_stale_blocks_snapshot_and_accept(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        path = self.manager.workspace_path(workspace)
        (path / "after-validation.txt").write_text("stale\n")
        with self.assertRaisesRegex(InvalidReviewTransition, "validation_stale"):
            self.service.snapshot_workspace("demo", workspace.workspace_id)
        with self.assertRaises(InvalidReviewTransition):
            self.service.review_task("demo", submission.task_id, "accepted")

    def test_rework_creates_new_workspace_and_preserves_history_feedback(self):
        submission, first = self.execute()
        first_workspace = first.workspaces[0]
        decided = self.service.review_task(
            "demo", submission.task_id, "rework_requested", reason="Add coverage"
        )
        self.assertEqual(decided.status, ReviewStatus.REWORK_REQUESTED)
        state = TaskStore(self.project).get_task(submission.task_id).state
        self.assertEqual(state.status, TaskStatus.QUEUED)
        self.assertEqual(state.rework_count, 1)
        self.assertEqual(state.review_feedback, "Add coverage")

        outcome = self.service.execute_task("demo", submission.task_id)
        self.assertTrue(outcome.success)
        details = self.service.get_task("demo", submission.task_id)
        self.assertEqual(len(details.workspaces), 2)
        self.assertEqual(len(details.reviews), 2)
        self.assertEqual(len(details.validations), 2)
        self.assertTrue(self.manager.workspace_path(first_workspace).exists())
        self.assertNotEqual(self.adapter.paths[0], self.adapter.paths[1])

    def test_reject_preserves_workspace_and_does_not_requeue(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        rejected = self.service.review_task(
            "demo", submission.task_id, "rejected", reason="Wrong behavior"
        )
        self.assertEqual(rejected.status, ReviewStatus.REJECTED)
        self.assertEqual(TaskStore(self.project).get_task(submission.task_id).state.status, TaskStatus.SUCCEEDED)
        self.assertTrue(self.manager.workspace_path(workspace).exists())
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.main_head)

    def test_diff_is_bounded_and_binary_is_metadata_only(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        path = self.manager.workspace_path(workspace)
        (path / "tracked.txt").write_text("changed\n")
        (path / "delete.txt").unlink()
        (path / "large.txt").write_text("x" * 2000)
        (path / "binary.bin").write_bytes(b"\x00\x01secret-binary")
        workspace = self.manager.complete_workspace(self.project, submission.task_id, workspace.workspace_id)
        diff = self.service.inspect_workspace_diff("demo", workspace.workspace_id)
        self.assertTrue(diff.truncated)
        self.assertLessEqual(len(diff.patch.encode()), 603)
        self.assertNotIn("secret-binary", diff.patch)

    def test_corrupt_review_is_visible_and_not_repaired(self):
        submission, _ = self.execute()
        root = self.project.tasks_dir / submission.task_id / "reviews"
        path = root / ("review_" + "a" * 32 + ".json")
        path.write_text("{broken")
        original = path.read_text()
        issues = self.service.list_issues()
        self.assertTrue(any(item["record_type"] == "review_state" for item in issues))
        self.assertEqual(path.read_text(), original)


if __name__ == "__main__":
    unittest.main()
