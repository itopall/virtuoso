import json
import tempfile
import unittest
from pathlib import Path

from fakes import FakeAdapter
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.events import EventDispatcher, TASK_COMPLETED
from virtuoso.core.models import ExecutionResult, TaskStatus
from virtuoso.core.orchestrator import Orchestrator
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore


def definition(key, fallback=None, fallback_on=None):
    return AgentDefinition(
        key=key,
        adapter_path="tests.fakes:FakeAdapter",
        display_name=key,
        enabled=True,
        executable="fake",
        timeout_seconds=1,
        fallback=fallback or [],
        fallback_on=fallback_on or [],
    )


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.project = ProjectStore.from_name(Path(self.temporary.name), "demo")
        self.tasks = TaskStore(self.project)

    def tearDown(self):
        self.temporary.cleanup()

    def test_fallback_records_real_completing_agent(self):
        primary = definition("primary", ["fallback"], ["quota"])
        fallback = definition("fallback")
        registry = AgentRegistry([primary, fallback], default_agent="primary")
        registry.register_instance(
            primary,
            FakeAdapter(
                "primary", [ExecutionResult(False, "primary", 1, error_type="quota")]
            ),
        )
        registry.register_instance(
            fallback,
            FakeAdapter("fallback", [ExecutionResult(True, "fallback", 0, stdout="done")]),
        )
        task = self.tasks.create_task("work", agent="primary")

        outcome = Orchestrator(registry).execute_task(
            self.tasks, task.state.id, "primary"
        )

        self.assertTrue(outcome.success)
        self.assertEqual(outcome.completed_by, "fallback")
        state = self.tasks.get_task(task.state.id).state
        self.assertEqual(state.status, TaskStatus.SUCCEEDED)
        self.assertEqual(state.agent, "fallback")
        self.assertEqual(state.attempt, 2)
        attempts = task.state_path.parent / "attempts"
        self.assertTrue((attempts / "attempt_001.json").is_file())
        self.assertEqual(
            json.loads((attempts / "attempt_002.json").read_text())["agent"],
            "fallback",
        )

    def test_final_failure_is_persisted(self):
        failed = definition("failed")
        registry = AgentRegistry([failed], default_agent="failed")
        registry.register_instance(
            failed,
            FakeAdapter(
                "failed",
                [ExecutionResult(False, "failed", 2, stderr="boom", error_type="nonzero_exit")],
            ),
        )
        task = self.tasks.create_task("work")

        outcome = Orchestrator(registry).execute_task(
            self.tasks, task.state.id, "failed"
        )

        self.assertFalse(outcome.success)
        state = self.tasks.get_task(task.state.id).state
        self.assertEqual(state.status, TaskStatus.FAILED)
        self.assertEqual(state.error, "boom")

    def test_invalid_agent_is_a_durable_controlled_failure(self):
        known = definition("known")
        registry = AgentRegistry([known], default_agent="known")
        task = self.tasks.create_task("work")

        outcome = Orchestrator(registry).execute_task(
            self.tasks, task.state.id, "missing"
        )

        self.assertFalse(outcome.success)
        self.assertEqual(outcome.result.error_type, "invalid_agent")
        state = self.tasks.get_task(task.state.id).state
        self.assertEqual(state.status, TaskStatus.FAILED)
        self.assertEqual(state.attempt, 1)

    def test_critical_completion_hook_failure_fails_workflow(self):
        successful = definition("successful")
        registry = AgentRegistry([successful], default_agent="successful")
        registry.register_instance(
            successful,
            FakeAdapter("successful", [ExecutionResult(True, "successful", 0)]),
        )
        dispatcher = EventDispatcher()
        dispatcher.subscribe(
            TASK_COMPLETED,
            lambda event: 1 / 0,
            critical=True,
            name="required-hook",
        )
        task = self.tasks.create_task("work")

        with self.assertLogs("virtuoso.core.events", level="ERROR"):
            outcome = Orchestrator(registry, dispatcher).execute_task(
                self.tasks, task.state.id, "successful"
            )

        self.assertFalse(outcome.success)
        self.assertEqual(outcome.result.error_type, "event_handler_failed")
        self.assertEqual(
            self.tasks.get_task(task.state.id).state.status, TaskStatus.FAILED
        )


if __name__ == "__main__":
    unittest.main()
