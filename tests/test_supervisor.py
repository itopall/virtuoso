import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fakes import FakeAdapter
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.models import ExecutionResult, TaskStatus
from virtuoso.core.supervisor import SupervisorAlreadyRunning, TaskSupervisor
from virtuoso.core.task_service import CoordinationService
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore


def fake_registry(*results):
    definition = AgentDefinition(
        key="fake",
        adapter_path="tests.fakes:FakeAdapter",
        display_name="Fake",
        enabled=True,
        executable="fake",
        timeout_seconds=1,
    )
    registry = AgentRegistry([definition], default_agent="fake")
    registry.register_instance(definition, FakeAdapter("fake", list(results)))
    return registry


class TaskSupervisorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def service(self, *results):
        return CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=fake_registry(*results),
        )

    def test_queued_task_is_executed_once_with_durable_run(self):
        service = self.service(ExecutionResult(True, "fake", 0, stdout="done"))
        submission = service.submit_task("work", project_name="demo")
        supervisor = TaskSupervisor(service)

        self.assertEqual(supervisor.run_once(), 1)
        self.assertEqual(supervisor.run_once(), 0)

        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        state = tasks.get_task(submission.task_id).state
        self.assertEqual(state.status, TaskStatus.SUCCEEDED)
        self.assertEqual(state.attempt, 1)
        self.assertEqual(len(list(tasks.iter_runs(submission.task_id))), 1)

    def test_single_supervisor_ownership_and_graceful_stop(self):
        service = self.service()
        first = TaskSupervisor(service, poll_interval_seconds=0.01)
        second = TaskSupervisor(service, poll_interval_seconds=0.01)
        first.start()
        try:
            with self.assertRaises(SupervisorAlreadyRunning):
                second.start()
        finally:
            self.assertTrue(first.stop())
        second.start()
        self.assertTrue(second.stop())

    def test_stale_supervisor_lock_is_recovered(self):
        service = self.service()
        lock_path = service.projects_root / ".virtuoso-supervisor.lock"
        lock_path.write_text(
            json.dumps(
                {
                    "owner": "dead",
                    "pid": 99999999,
                    "timestamp": (
                        datetime.now(timezone.utc) - timedelta(hours=1)
                    ).isoformat(),
                    "token": "old",
                }
            ),
            encoding="utf-8",
        )
        supervisor = TaskSupervisor(
            service, poll_interval_seconds=0.01, stale_lock_seconds=1
        )
        supervisor.start()
        self.assertTrue(supervisor.stop())


if __name__ == "__main__":
    unittest.main()
