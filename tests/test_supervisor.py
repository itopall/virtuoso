import json
import os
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

    def service(self, *results, **overrides):
        return CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=fake_registry(*results),
            **overrides,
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

    def test_stale_dead_run_is_orphaned_and_blocked_by_default(self):
        service = self.service()
        submission = service.submit_task("work", project_name="demo")
        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        _, run = tasks.begin_run(submission.task_id, "fake")
        stale = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        tasks.update_run(
            submission.task_id,
            run.state.run_id,
            pid=99999999,
            heartbeat_at=stale,
        )

        TaskSupervisor(service, orphan_after_seconds=1).run_once()

        state = tasks.get_task(submission.task_id).state
        self.assertEqual(state.status, TaskStatus.BLOCKED)
        self.assertEqual(state.last_failure_type, "orphaned")
        self.assertEqual(
            tasks.get_run(submission.task_id, run.state.run_id).state.status.value,
            "orphaned",
        )

    def test_live_pid_is_never_reexecuted_even_with_stale_heartbeat(self):
        service = self.service()
        submission = service.submit_task("work", project_name="demo")
        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        _, run = tasks.begin_run(submission.task_id, "fake")
        tasks.update_run(
            submission.task_id,
            run.state.run_id,
            pid=os.getpid(),
            heartbeat_at=(
                datetime.now(timezone.utc) - timedelta(hours=1)
            ).isoformat(),
        )

        self.assertEqual(
            TaskSupervisor(service, orphan_after_seconds=1).run_once(), 0
        )
        self.assertEqual(
            tasks.get_task(submission.task_id).state.status, TaskStatus.RUNNING
        )

    def test_orphan_retry_policy_requeues_only_with_budget(self):
        service = self.service(
            ExecutionResult(True, "fake", 0, stdout="recovered"),
            orphan_policy="retry",
            max_retries=1,
            retry_delay_seconds=0,
        )
        submission = service.submit_task("work", project_name="demo")
        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        _, run = tasks.begin_run(submission.task_id, "fake")
        tasks.update_run(
            submission.task_id,
            run.state.run_id,
            pid=99999999,
            heartbeat_at=(
                datetime.now(timezone.utc) - timedelta(hours=1)
            ).isoformat(),
        )
        supervisor = TaskSupervisor(service, orphan_after_seconds=1)

        supervisor.run_once()
        waiting = tasks.get_task(submission.task_id).state
        self.assertEqual(waiting.status, TaskStatus.RETRY_WAIT)
        self.assertEqual(waiting.retry_count, 1)

        supervisor.run_once()
        recovered = tasks.get_task(submission.task_id).state
        self.assertEqual(recovered.status, TaskStatus.SUCCEEDED)
        self.assertEqual(recovered.attempt, 2)
        self.assertEqual(len(list(tasks.iter_runs(submission.task_id))), 2)

    def test_automatic_retry_respects_taxonomy_delay_and_limit(self):
        service = self.service(
            ExecutionResult(False, "fake", None, error_type="timeout"),
            ExecutionResult(False, "fake", None, error_type="timeout"),
            max_retries=1,
            retry_delay_seconds=0,
        )
        submission = service.submit_task("work", project_name="demo")
        supervisor = TaskSupervisor(service)
        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)

        supervisor.run_once()
        self.assertEqual(
            tasks.get_task(submission.task_id).state.status, TaskStatus.RETRY_WAIT
        )
        supervisor.run_once()
        final = tasks.get_task(submission.task_id).state
        self.assertEqual(final.status, TaskStatus.FAILED)
        self.assertEqual(final.retry_count, 1)
        self.assertEqual(final.attempt, 2)
        self.assertEqual(len(list(tasks.iter_runs(submission.task_id))), 2)

    def test_non_retryable_failure_is_not_scheduled(self):
        service = self.service(
            ExecutionResult(False, "fake", 2, error_type="nonzero_exit"),
            max_retries=3,
            retry_delay_seconds=0,
        )
        submission = service.submit_task("work", project_name="demo")
        TaskSupervisor(service).run_once()
        project = ProjectStore.from_name(service.projects_root, "demo")
        state = TaskStore(project).get_task(submission.task_id).state
        self.assertEqual(state.status, TaskStatus.FAILED)
        self.assertEqual(state.retry_count, 0)

    def test_manual_retry_requeues_without_overwriting_history(self):
        service = self.service(
            ExecutionResult(False, "fake", 2, error_type="nonzero_exit"),
            ExecutionResult(True, "fake", 0, stdout="fixed"),
        )
        submission = service.submit_task("work", project_name="demo")
        supervisor = TaskSupervisor(service)
        supervisor.run_once()
        service.retry_task("demo", submission.task_id)
        supervisor.run_once()

        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        state = tasks.get_task(submission.task_id).state
        self.assertEqual(state.status, TaskStatus.SUCCEEDED)
        self.assertEqual(state.retry_count, 1)
        self.assertEqual(state.attempt, 2)
        self.assertEqual(len(list(tasks.iter_runs(submission.task_id))), 2)

    def test_retry_delay_prevents_early_execution(self):
        service = self.service(
            ExecutionResult(False, "fake", None, error_type="timeout"),
            ExecutionResult(True, "fake", 0),
            max_retries=1,
            retry_delay_seconds=60,
        )
        submission = service.submit_task("work", project_name="demo")
        supervisor = TaskSupervisor(service)
        supervisor.run_once()
        self.assertEqual(supervisor.run_once(), 0)
        project = ProjectStore.from_name(service.projects_root, "demo")
        state = TaskStore(project).get_task(submission.task_id).state
        self.assertEqual(state.status, TaskStatus.RETRY_WAIT)
        self.assertEqual(state.attempt, 1)

    def test_fallback_and_supervisor_retry_remain_separate(self):
        primary = AgentDefinition(
            key="primary",
            adapter_path="tests.fakes:FakeAdapter",
            display_name="Primary",
            enabled=True,
            executable="primary",
            timeout_seconds=1,
            fallback=["fallback"],
            fallback_on=["quota"],
        )
        fallback = AgentDefinition(
            key="fallback",
            adapter_path="tests.fakes:FakeAdapter",
            display_name="Fallback",
            enabled=True,
            executable="fallback",
            timeout_seconds=1,
        )
        registry = AgentRegistry([primary, fallback], default_agent="primary")
        registry.register_instance(
            primary,
            FakeAdapter(
                "primary",
                [
                    ExecutionResult(False, "primary", 1, error_type="quota"),
                    ExecutionResult(True, "primary", 0, stdout="retry success"),
                ],
            ),
        )
        registry.register_instance(
            fallback,
            FakeAdapter(
                "fallback",
                [ExecutionResult(False, "fallback", None, error_type="timeout")],
            ),
        )
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=registry,
            max_retries=1,
            retry_delay_seconds=0,
        )
        submission = service.submit_task("work", project_name="demo")
        supervisor = TaskSupervisor(service)

        supervisor.run_once()
        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        self.assertEqual(
            tasks.get_task(submission.task_id).state.status, TaskStatus.RETRY_WAIT
        )
        supervisor.run_once()

        state = tasks.get_task(submission.task_id).state
        self.assertEqual(state.status, TaskStatus.SUCCEEDED)
        self.assertEqual(state.agent, "primary")
        self.assertEqual(state.requested_agent, "primary")
        self.assertEqual(state.attempt, 3)
        self.assertEqual(len(list(tasks.iter_runs(submission.task_id))), 3)


if __name__ == "__main__":
    unittest.main()
