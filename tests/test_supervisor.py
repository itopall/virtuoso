import os
import sys
import threading
import time
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fakes import FakeAdapter, ScriptAdapter
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.models import ExecutionResult, TaskStatus
from virtuoso.core.supervisor import TaskSupervisor
from virtuoso.core.task_service import CoordinationService
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.task_store import InvalidTaskTransition
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.lease import SupervisorLease
from virtuoso.storage.locking import process_is_alive
from virtuoso.storage.process_identity import get_process_identity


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


class BlockingSuccessAdapter:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def execute(
        self, task_path, project_path, *, control=None, execution_path=None
    ):
        self.started.set()
        self.release.wait(timeout=3)
        return ExecutionResult(True, "blocking", 0, stdout="finished")


class CountingBlockingAdapter(BlockingSuccessAdapter):
    def __init__(self):
        super().__init__()
        self.calls = 0
        self._lock = threading.Lock()

    def execute(
        self, task_path, project_path, *, control=None, execution_path=None
    ):
        with self._lock:
            self.calls += 1
        return super().execute(
            task_path,
            project_path,
            control=control,
            execution_path=execution_path,
        )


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

    def wait_state(self, supervisor, expected, timeout=2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if supervisor.state == expected:
                return
            time.sleep(0.01)
        self.fail(f"Supervisor did not reach {expected}; current={supervisor.state}")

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
        options = {
            "poll_interval_seconds": 0.01,
            "lease_heartbeat_seconds": 0.02,
            "lease_timeout_seconds": 0.2,
            "standby_poll_seconds": 0.01,
        }
        first = TaskSupervisor(service, **options)
        second = TaskSupervisor(service, **options)
        first.start()
        self.wait_state(first, "active")
        second.start()
        self.wait_state(second, "standby")
        try:
            self.assertEqual(first.state, "active")
            self.assertEqual(second.state, "standby")
        finally:
            self.assertTrue(first.stop())
        self.wait_state(second, "active")
        self.assertTrue(second.stop())

    def test_expired_supervisor_lease_is_recovered(self):
        service = self.service()
        lease = SupervisorLease(
            service.projects_root / ".virtuoso" / "supervisor.lease",
            owner_id="expired",
            timeout_seconds=0.02,
        )
        lease.try_acquire()
        time.sleep(0.04)
        supervisor = TaskSupervisor(
            service,
            poll_interval_seconds=0.01,
            lease_heartbeat_seconds=0.02,
            lease_timeout_seconds=0.2,
            standby_poll_seconds=0.01,
        )
        supervisor.start()
        self.wait_state(supervisor, "active")
        self.assertTrue(supervisor.stop())

    def test_standby_waits_for_healthy_owner_then_takes_over(self):
        service = self.service(ExecutionResult(True, "fake", 0, stdout="done"))
        submission = service.submit_task("work", project_name="demo")
        # The owner's lease is long enough that it cannot expire before the
        # test has observed standby, however slow the machine is.
        active = SupervisorLease(
            service.projects_root / ".virtuoso" / "supervisor.lease",
            owner_id="crashed-active",
            timeout_seconds=30,
        )
        self.assertTrue(active.try_acquire().acquired)
        standby = TaskSupervisor(
            service,
            poll_interval_seconds=0.01,
            lease_heartbeat_seconds=0.02,
            lease_timeout_seconds=0.2,
            standby_poll_seconds=0.01,
        )
        standby.start()
        try:
            self.wait_state(standby, "standby", timeout=5)
            project = ProjectStore.from_name(service.projects_root, "demo")
            tasks = TaskStore(project)
            # Several standby polls against the healthy owner must not take
            # over or claim the queued task.
            time.sleep(0.1)
            self.assertEqual(standby.state, "standby")
            self.assertEqual(
                tasks.get_task(submission.task_id).state.status, TaskStatus.QUEUED
            )

            # The owner crashes: its last heartbeat carries a short expiry and
            # no further renewal follows.
            active.timeout_seconds = 0.05
            active.renew()

            self.wait_state(standby, "active", timeout=5)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if tasks.get_task(submission.task_id).state.status == TaskStatus.SUCCEEDED:
                    break
                time.sleep(0.01)
            else:
                self.fail("standby takeover did not execute queued task")
        finally:
            # Stop before tearDown removes the directory the supervisor writes to.
            stopped = standby.stop()
        self.assertTrue(stopped)
        self.assertEqual(len(list(tasks.iter_runs(submission.task_id))), 1)
        events = standby.runtime.read_events()
        self.assertIn("supervisor.standby", [item["event"] for item in events])
        self.assertIn("supervisor.takeover", [item["event"] for item in events])

    def test_supervisor_lease_heartbeat_updates_runtime_health(self):
        service = self.service()
        supervisor = TaskSupervisor(
            service,
            poll_interval_seconds=0.01,
            lease_heartbeat_seconds=0.03,
            lease_timeout_seconds=0.3,
        )
        supervisor.start()
        self.wait_state(supervisor, "active")
        first = supervisor.runtime.read_health()["heartbeat_at"]
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            current = supervisor.runtime.read_health()["heartbeat_at"]
            if current != first:
                break
            time.sleep(0.01)
        else:
            self.fail("supervisor lease heartbeat did not renew")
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
        events = [item["event"] for item in read_audit_log(project.log_path)]
        self.assertIn("task.orphaned", events)
        self.assertIn("task.recovered", events)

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

    def test_pid_identity_mismatch_is_treated_as_orphan(self):
        service = self.service()
        submission = service.submit_task("work", project_name="demo")
        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        _, run = tasks.begin_run(submission.task_id, "fake")
        tasks.update_run(
            submission.task_id,
            run.state.run_id,
            pid=os.getpid(),
            process_start_identity="reused-pid-token",
            heartbeat_at=(
                datetime.now(timezone.utc) - timedelta(hours=1)
            ).isoformat(),
        )

        TaskSupervisor(service, orphan_after_seconds=1).run_once()

        self.assertEqual(
            tasks.get_task(submission.task_id).state.status, TaskStatus.BLOCKED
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

    def test_running_process_cancel_is_durable_and_terminates(self):
        definition = AgentDefinition(
            key="script",
            adapter_path="tests.fakes:ScriptAdapter",
            display_name="Script",
            enabled=True,
            executable="python",
            timeout_seconds=10,
        )
        registry = AgentRegistry([definition], default_agent="script")
        registry.register_instance(
            definition,
            ScriptAdapter("script", "import time; time.sleep(10)"),
        )
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=registry,
            heartbeat_seconds=0.1,
            cancel_grace_seconds=0.1,
        )
        submission = service.submit_task("work", project_name="demo")
        supervisor = TaskSupervisor(service)
        worker = threading.Thread(target=supervisor.run_once)
        worker.start()
        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            state = tasks.get_task(submission.task_id).state
            if state.active_run_id:
                run = tasks.get_run(submission.task_id, state.active_run_id).state
                if run.pid:
                    break
            time.sleep(0.01)
        else:
            self.fail("agent process did not start")

        first_heartbeat = run.heartbeat_at
        heartbeat_deadline = time.monotonic() + 1
        while time.monotonic() < heartbeat_deadline:
            current_run = tasks.get_run(
                submission.task_id, state.active_run_id
            ).state
            if current_run.heartbeat_at != first_heartbeat:
                break
            time.sleep(0.02)
        else:
            self.fail("durable heartbeat was not updated")

        first = service.cancel_task("demo", submission.task_id)
        second = service.cancel_task("demo", submission.task_id)
        self.assertEqual(first.state.status, TaskStatus.CANCEL_REQUESTED)
        self.assertEqual(second.state.status, TaskStatus.CANCEL_REQUESTED)
        worker.join(timeout=3)

        self.assertFalse(worker.is_alive())
        final = tasks.get_task(submission.task_id).state
        self.assertEqual(final.status, TaskStatus.CANCELLED)
        runs = list(tasks.iter_runs(submission.task_id))
        self.assertEqual(runs[-1].state.status.value, "cancelled")
        events = [item["event"] for item in read_audit_log(project.log_path)]
        self.assertIn("task.cancel_requested", events)
        self.assertIn("task.cancelled", events)

    def test_concurrent_claim_does_not_duplicate_agent_execution(self):
        definition = AgentDefinition(
            key="counting",
            adapter_path="tests.fakes:FakeAdapter",
            display_name="Counting",
            enabled=True,
            executable="counting",
            timeout_seconds=3,
        )
        registry = AgentRegistry([definition], default_agent="counting")
        adapter = CountingBlockingAdapter()
        registry.register_instance(definition, adapter)
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=registry,
        )
        submission = service.submit_task("work", project_name="demo")
        outcomes = []

        def execute():
            outcomes.append(service.execute_task("demo", submission.task_id))

        first = threading.Thread(target=execute)
        second = threading.Thread(target=execute)
        first.start()
        self.assertTrue(adapter.started.wait(timeout=2))
        second.start()
        time.sleep(0.05)
        adapter.release.set()
        first.join(timeout=3)
        second.join(timeout=3)

        self.assertEqual(adapter.calls, 1)
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(
            {item.result.error_type for item in outcomes},
            {None, "task_not_runnable"},
        )
        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        self.assertEqual(
            tasks.get_task(submission.task_id).state.status, TaskStatus.SUCCEEDED
        )
        self.assertEqual(len(list(tasks.iter_runs(submission.task_id))), 1)

    def test_run_records_supervisor_ownership(self):
        service = self.service(ExecutionResult(True, "fake", 0, stdout="done"))
        submission = service.submit_task("work", project_name="demo")
        supervisor = TaskSupervisor(service, owner_id="owner-test")

        supervisor.run_once()

        project = ProjectStore.from_name(service.projects_root, "demo")
        run = list(TaskStore(project).iter_runs(submission.task_id))[0].state
        owner_identity = get_process_identity(os.getpid())
        self.assertEqual(run.owner_supervisor_id, "owner-test")
        self.assertEqual(
            run.owner_process_start_identity,
            owner_identity.start_token if owner_identity else None,
        )

    def test_bounded_drain_stops_new_claims_and_allows_active_task_to_finish(self):
        definition = AgentDefinition(
            key="blocking",
            adapter_path="tests.fakes:FakeAdapter",
            display_name="Blocking",
            enabled=True,
            executable="blocking",
            timeout_seconds=3,
        )
        registry = AgentRegistry([definition], default_agent="blocking")
        adapter = BlockingSuccessAdapter()
        registry.register_instance(definition, adapter)
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=registry,
        )
        first = service.submit_task("first", project_name="demo")
        second = service.submit_task("second", project_name="demo")
        supervisor = TaskSupervisor(
            service,
            poll_interval_seconds=0.01,
            lease_heartbeat_seconds=0.02,
            lease_timeout_seconds=0.3,
            drain_seconds=1,
        )
        supervisor.start()
        self.assertTrue(adapter.started.wait(timeout=2))
        active_task_id = supervisor.active_task_id
        self.assertIn(active_task_id, {first.task_id, second.task_id})
        queued_task_id = (
            second.task_id if active_task_id == first.task_id else first.task_id
        )
        stop_result = []
        stopper = threading.Thread(target=lambda: stop_result.append(supervisor.stop()))
        stopper.start()
        self.wait_state(supervisor, "draining")
        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        self.assertEqual(tasks.get_task(queued_task_id).state.status, TaskStatus.QUEUED)

        adapter.release.set()
        stopper.join(timeout=2)

        self.assertEqual(stop_result, [True])
        self.assertEqual(
            tasks.get_task(active_task_id).state.status, TaskStatus.SUCCEEDED
        )
        self.assertEqual(tasks.get_task(queued_task_id).state.status, TaskStatus.QUEUED)
        self.assertEqual(supervisor.state, "stopped")

    def test_drain_timeout_is_visible_without_forcing_active_execution(self):
        definition = AgentDefinition(
            key="blocking",
            adapter_path="tests.fakes:FakeAdapter",
            display_name="Blocking",
            enabled=True,
            executable="blocking",
            timeout_seconds=3,
        )
        registry = AgentRegistry([definition], default_agent="blocking")
        adapter = BlockingSuccessAdapter()
        registry.register_instance(definition, adapter)
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=registry,
        )
        service.submit_task("work", project_name="demo")
        supervisor = TaskSupervisor(
            service,
            poll_interval_seconds=0.01,
            lease_heartbeat_seconds=0.02,
            lease_timeout_seconds=0.3,
            drain_seconds=0.02,
        )
        supervisor.start()
        self.assertTrue(adapter.started.wait(timeout=2))

        self.assertFalse(supervisor.stop())
        self.assertEqual(supervisor.state, "degraded")
        self.assertFalse(adapter.release.is_set())

        adapter.release.set()
        deadline = time.monotonic() + 2
        while supervisor.is_running and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(supervisor.is_running)
        self.assertEqual(supervisor.state, "stopped")

    def test_shutdown_stops_tracked_agent_and_drains_without_orphan(self):
        definition = AgentDefinition(
            key="script",
            adapter_path="tests.fakes:ScriptAdapter",
            display_name="Script",
            enabled=True,
            executable=sys.executable,
            timeout_seconds=30,
        )
        registry = AgentRegistry([definition], default_agent="script")
        registry.register_instance(
            definition,
            ScriptAdapter("script", "import time; time.sleep(30)", 30),
        )
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=registry,
            max_retries=1,
        )
        submission = service.submit_task("modify code", project_name="demo")
        supervisor = TaskSupervisor(
            service,
            poll_interval_seconds=0.01,
            lease_heartbeat_seconds=0.02,
            lease_timeout_seconds=0.3,
            drain_seconds=2,
        )
        supervisor.start()
        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        deadline = time.monotonic() + 3
        run = None
        while time.monotonic() < deadline:
            runs = list(tasks.iter_runs(submission.task_id))
            if runs and runs[-1].state.pid:
                run = runs[-1].state
                break
            time.sleep(0.02)
        self.assertIsNotNone(run)
        agent_pid = run.pid

        self.assertTrue(supervisor.stop())

        self.assertFalse(supervisor.is_running)
        self.assertEqual(supervisor.state, "stopped")
        self.assertFalse(process_is_alive(agent_pid))
        finished = list(tasks.iter_runs(submission.task_id))[-1].state
        self.assertEqual(finished.error_type, "supervisor_shutdown")
        self.assertIn(
            tasks.get_task(submission.task_id).state.status,
            {TaskStatus.FAILED, TaskStatus.RETRY_WAIT},
        )

    def test_cancel_after_success_is_rejected_without_corruption(self):
        service = self.service(ExecutionResult(True, "fake", 0))
        submission = service.submit_task("work", project_name="demo")
        TaskSupervisor(service).run_once()
        with self.assertRaises(InvalidTaskTransition):
            service.cancel_task("demo", submission.task_id)
        project = ProjectStore.from_name(service.projects_root, "demo")
        self.assertEqual(
            TaskStore(project).get_task(submission.task_id).state.status,
            TaskStatus.SUCCEEDED,
        )

    def test_cancel_request_wins_race_before_success_is_persisted(self):
        definition = AgentDefinition(
            key="blocking",
            adapter_path="tests.fakes:FakeAdapter",
            display_name="Blocking",
            enabled=True,
            executable="blocking",
            timeout_seconds=3,
        )
        registry = AgentRegistry([definition], default_agent="blocking")
        adapter = BlockingSuccessAdapter()
        registry.register_instance(definition, adapter)
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=registry,
        )
        submission = service.submit_task("work", project_name="demo")
        worker = threading.Thread(target=TaskSupervisor(service).run_once)
        worker.start()
        self.assertTrue(adapter.started.wait(timeout=2))

        service.cancel_task("demo", submission.task_id)
        adapter.release.set()
        worker.join(timeout=3)

        project = ProjectStore.from_name(service.projects_root, "demo")
        self.assertEqual(
            TaskStore(project).get_task(submission.task_id).state.status,
            TaskStatus.CANCELLED,
        )
        terminal_events = [
            item["event"]
            for item in read_audit_log(project.log_path)
            if item["event"]
            in {"task.completed", "task.failed", "task.cancelled"}
        ]
        self.assertEqual(terminal_events, ["task.cancelled"])

    def test_restart_completes_dead_cancel_requested_run(self):
        service = self.service()
        submission = service.submit_task("work", project_name="demo")
        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        _, run = tasks.begin_run(submission.task_id, "fake")
        tasks.update_run(submission.task_id, run.state.run_id, pid=99999999)
        service.cancel_task("demo", submission.task_id)

        TaskSupervisor(service).run_once()

        self.assertEqual(
            tasks.get_task(submission.task_id).state.status, TaskStatus.CANCELLED
        )

    def test_resume_requeues_without_deleting_run_history(self):
        service = self.service()
        submission = service.submit_task("work", project_name="demo")
        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        _, run = tasks.begin_run(submission.task_id, "fake")
        tasks.request_cancel(submission.task_id)
        tasks.complete_cancel(submission.task_id)

        resumed = service.resume_task("demo", submission.task_id)

        self.assertEqual(resumed.state.status, TaskStatus.QUEUED)
        self.assertEqual(resumed.state.attempt, 1)
        self.assertEqual(len(list(tasks.iter_runs(submission.task_id))), 1)

    def test_blocked_task_can_resume_without_incrementing_retry(self):
        service = self.service()
        submission = service.submit_task("work", project_name="demo")
        project = ProjectStore.from_name(service.projects_root, "demo")
        tasks = TaskStore(project)
        tasks.mark_blocked(submission.task_id, "operator review")

        resumed = service.resume_task("demo", submission.task_id)

        self.assertEqual(resumed.state.status, TaskStatus.QUEUED)
        self.assertEqual(resumed.state.retry_count, 0)

    def test_cancel_already_failed_task_is_rejected(self):
        service = self.service(
            ExecutionResult(False, "fake", 2, error_type="nonzero_exit")
        )
        submission = service.submit_task("work", project_name="demo")
        TaskSupervisor(service).run_once()
        with self.assertRaises(InvalidTaskTransition):
            service.cancel_task("demo", submission.task_id)

    def test_resume_and_retry_reject_unsupported_states(self):
        service = self.service(ExecutionResult(True, "fake", 0))
        submission = service.submit_task("work", project_name="demo")
        TaskSupervisor(service).run_once()
        with self.assertRaises(InvalidTaskTransition):
            service.resume_task("demo", submission.task_id)
        with self.assertRaises(InvalidTaskTransition):
            service.retry_task("demo", submission.task_id)


if __name__ == "__main__":
    unittest.main()
