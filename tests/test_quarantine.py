import tempfile
import unittest
from pathlib import Path

from fakes import FakeAdapter
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.models import ExecutionResult
from virtuoso.core.supervisor import TaskSupervisor
from virtuoso.core.task_service import CoordinationService
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore


def registry():
    definition = AgentDefinition(
        key="fake",
        adapter_path="tests.fakes:FakeAdapter",
        display_name="Fake",
        enabled=True,
        executable="fake",
        timeout_seconds=1,
    )
    agents = AgentRegistry([definition], default_agent="fake")
    agents.register_instance(
        definition, FakeAdapter("fake", [ExecutionResult(True, "fake", 0)])
    )
    return agents


class QuarantineTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.service = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=registry(),
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_malformed_task_is_not_executed_and_source_is_unchanged(self):
        submission = self.service.submit_task("work", project_name="demo")
        project = ProjectStore.from_name(self.service.projects_root, "demo")
        task = TaskStore(project).get_task(submission.task_id)
        malformed = "{not-json\n"
        task.state_path.write_text(malformed, encoding="utf-8")

        self.assertEqual(TaskSupervisor(self.service).run_once(), 0)

        self.assertEqual(task.state_path.read_text(encoding="utf-8"), malformed)
        issues = self.service.list_issues()
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["record_type"], "task_state")
        self.assertIn(submission.task_id, issues[0]["path"])

    def test_malformed_run_is_visible_without_hiding_valid_task(self):
        submission = self.service.submit_task("work", project_name="demo")
        project = ProjectStore.from_name(self.service.projects_root, "demo")
        tasks = TaskStore(project)
        _, run = tasks.begin_run(submission.task_id, "fake")
        malformed = "[broken\n"
        run.state_path.write_text(malformed, encoding="utf-8")

        visible = self.service.list_tasks("demo")
        issues = self.service.list_issues()

        self.assertEqual([item.state.id for item in visible], [submission.task_id])
        self.assertEqual(run.state_path.read_text(encoding="utf-8"), malformed)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["record_type"], "run_state")


if __name__ == "__main__":
    unittest.main()
