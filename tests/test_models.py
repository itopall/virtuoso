import unittest

from virtuoso.core.models import Event, ExecutionResult, TaskState, TaskStatus


class DomainModelTests(unittest.TestCase):
    def test_task_state_round_trip(self):
        state = TaskState(
            id="task-1",
            project="demo",
            status=TaskStatus.RUNNING,
            attempt=1,
            created_at="2026-01-01T00:00:00+00:00",
        )
        self.assertEqual(TaskState.from_dict(state.to_dict()), state)

    def test_execution_result_and_event_are_serializable(self):
        result = ExecutionResult(True, "fake", 0)
        event = Event("task.completed", "now", "demo", payload=result.to_dict())
        self.assertTrue(event.to_dict()["payload"]["success"])


if __name__ == "__main__":
    unittest.main()
