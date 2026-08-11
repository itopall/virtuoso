import tempfile
import unittest
from pathlib import Path

from virtuoso.core.models import TaskStatus
from virtuoso.storage.project_store import ProjectBoundaryError, ProjectStore
from virtuoso.storage.task_store import InvalidTaskTransition, TaskStore


class TaskStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.project = ProjectStore.from_name(Path(self.temporary.name), "demo")
        self.tasks = TaskStore(self.project)

    def tearDown(self):
        self.temporary.cleanup()

    def test_tasks_have_unique_ids_and_durable_state(self):
        first = self.tasks.create_task("first", agent="fake")
        second = self.tasks.create_task("second", agent="fake")
        self.assertNotEqual(first.state.id, second.state.id)
        self.assertEqual(self.tasks.get_task(first.state.id).state.status, TaskStatus.QUEUED)

    def test_state_transitions_are_validated(self):
        record = self.tasks.create_task("work")
        running = self.tasks.mark_running(record.state.id, "fake")
        self.assertEqual(running.state.attempt, 1)
        failed = self.tasks.mark_failed(record.state.id, "boom")
        self.assertEqual(failed.state.status, TaskStatus.FAILED)
        self.assertEqual(self.tasks.get_task(record.state.id).state.error, "boom")
        with self.assertRaises(InvalidTaskTransition):
            self.tasks.mark_running(record.state.id, "again")

    def test_legacy_task_documents_remain_readable(self):
        legacy = self.project.tasks_dir / "task_20200101_010101.md"
        legacy.write_text("legacy", encoding="utf-8")
        self.assertIn(legacy, list(self.tasks.iter_task_documents()))

    def test_task_traversal_is_rejected(self):
        with self.assertRaises(ProjectBoundaryError):
            self.tasks.get_task("../escape")


if __name__ == "__main__":
    unittest.main()
