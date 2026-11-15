import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from fakes import FakeAdapter
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.models import ExecutionResult, TaskStatus
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.task_service import generate_project_slug
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.locking import LockManager
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.vcs.git import GitAdapter


def registry_with(result=None):
    definition = AgentDefinition(
        key="fake",
        adapter_path="tests.fakes:FakeAdapter",
        display_name="Fake",
        enabled=True,
        executable="fake",
        timeout_seconds=1,
    )
    registry = AgentRegistry([definition], default_agent="fake")
    if result:
        registry.register_instance(definition, FakeAdapter("fake", [result]))
    return registry


class CoordinationServiceTests(unittest.TestCase):
    def test_slug_generation_preserves_legacy_turkish_mapping(self):
        self.assertEqual(
            generate_project_slug("hikaye anlatıcı bir mobil uygulama"),
            "hikaye-anlatici-bir-mobil",
        )

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def service(self, registry=None, **kwargs):
        return CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=registry or registry_with(),
            **kwargs,
        )

    def test_submission_creates_durable_unified_task_and_audit(self):
        service = self.service()
        first = service.submit_task(
            "Example project task", agent="fake", source="test"
        )
        second = service.submit_task(
            "Example project task", agent="fake", source="test"
        )
        self.assertNotEqual(first.task_id, second.task_id)
        content = first.task_path.read_text(encoding="utf-8")
        self.assertIn("**Source:** test", content)
        self.assertIn("**Agent:** fake", content)
        project = ProjectStore.from_name(service.projects_root, first.project)
        events = read_audit_log(project.log_path, project=first.project)
        self.assertIn("task.created", [event["event"] for event in events])

    def test_invalid_agent_does_not_create_project(self):
        service = self.service()
        with self.assertRaises(KeyError):
            service.submit_task("work", agent="missing")
        self.assertEqual(list(service.projects_root.iterdir()), [])

    def test_oversized_upload_is_rejected_before_project_creation(self):
        service = self.service(max_upload_bytes=3)
        with self.assertRaisesRegex(ValueError, "Upload exceeds"):
            service.submit_task(
                "work",
                agent="fake",
                project_name="should-not-exist",
                asset_name="file.bin",
                asset_content=b"four",
            )
        self.assertEqual(list(service.projects_root.iterdir()), [])

    def test_asset_filename_is_sanitized_inside_project(self):
        service = self.service()
        submission = service.submit_task(
            "work",
            agent="fake",
            project_name="safe",
            asset_name="../../secret.txt",
            asset_content=b"content",
        )
        self.assertIsNotNone(submission.asset_path)
        self.assertEqual(submission.asset_path.parent.name, "assets")
        self.assertTrue(submission.asset_path.name.endswith("_secret.txt"))

    def test_execution_updates_state_handoff_and_failure_audit(self):
        registry = registry_with(
            ExecutionResult(
                False, "fake", 2, stderr="boom", error_type="nonzero_exit"
            )
        )
        service = self.service(registry)
        submission = service.submit_task("Work item", project_name="demo")

        outcome = service.execute_task(
            submission.project, submission.task_id, submission.agent
        )

        self.assertFalse(outcome.success)
        project = ProjectStore.from_name(service.projects_root, "demo")
        state = TaskStore(project).get_task(submission.task_id).state
        self.assertEqual(state.status, TaskStatus.FAILED)
        self.assertIn("başarısız", project.handoff_path.read_text(encoding="utf-8"))
        events = read_audit_log(project.log_path, project="demo")
        self.assertIn("task.failed", [event["event"] for event in events])

    def test_external_coordination_state_is_not_sent_to_source_vcs(self):
        source = self.root / "source"
        source.mkdir()
        subprocess.run(["git", "init"], cwd=source, check=True, capture_output=True)
        vcs = GitAdapter.discover(source)
        vcs.commit = Mock(side_effect=AssertionError("external state reached source VCS"))
        service = CoordinationService(
            repository_root=source,
            projects_root=self.root / "external-projects",
            agent_registry=registry_with(ExecutionResult(True, "fake", 0)),
            vcs=vcs,
        )
        submission = service.submit_task("inspect", project_name="demo")

        outcome = service.execute_task("demo", submission.task_id)

        self.assertTrue(outcome.success, outcome.result.stderr)
        vcs.commit.assert_not_called()

    def test_project_lock_collision_blocks_queued_task(self):
        service = self.service(lock_timeout_seconds=0.02)
        submission = service.submit_task("Work item", project_name="demo")
        project = ProjectStore.from_name(service.projects_root, "demo")
        manager = LockManager(project.ai_dir)

        with manager.project_lock(owner="other"):
            outcome = service.execute_task("demo", submission.task_id)

        self.assertEqual(outcome.result.error_type, "lock_timeout")
        state = TaskStore(project).get_task(submission.task_id).state
        self.assertEqual(state.status, TaskStatus.BLOCKED)

    def test_new_project_initializes_git_repository_with_clean_baseline(self):
        service = self.service()
        submission = service.submit_task("Build feature", project_name="brand-new")
        project_dir = service.projects_root / "brand-new"

        self.assertTrue((project_dir / ".git").exists())
        self.assertTrue((project_dir / ".gitignore").exists())
        self.assertIn(".ai", (project_dir / ".gitignore").read_text(encoding="utf-8"))
        self.assertTrue((project_dir / "README.md").exists())

        status = subprocess.run(
            ["git", "-C", str(project_dir), "status", "--porcelain=v1", "--untracked-files=all"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(status.stdout.strip(), "")

        head = subprocess.run(
            ["git", "-C", str(project_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(len(head.stdout.strip()), 40)

        # Idempotence: re-running does not produce duplicate commits
        project = ProjectStore.from_name(service.projects_root, "brand-new")
        service.ensure_project_repository(project)
        head_after = subprocess.run(
            ["git", "-C", str(project_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(head.stdout.strip(), head_after.stdout.strip())


if __name__ == "__main__":
    unittest.main()
