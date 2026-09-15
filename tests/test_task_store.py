import tempfile
import unittest
from pathlib import Path

from virtuoso.core.models import ExecutionResult, RunStatus, TaskStatus
from virtuoso.storage.project_store import ProjectBoundaryError, ProjectStore
from virtuoso.storage.outbox import OutboxStore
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

    def test_run_records_are_unique_persisted_and_linked_to_attempt(self):
        task = self.tasks.create_task("work", agent="fake")
        claimed, run = self.tasks.begin_run(
            task.state.id,
            "fake",
            owner_pid=123,
            owner_supervisor_id="supervisor-one",
            owner_process_start_identity="owner-start-token",
        )

        self.assertEqual(claimed.state.status, TaskStatus.RUNNING)
        self.assertEqual(claimed.state.active_run_id, run.state.run_id)
        self.assertEqual(run.state.status, RunStatus.STARTING)
        self.assertEqual(run.state.attempt, 1)
        self.assertEqual(run.state.owner_pid, 123)
        self.assertEqual(run.state.owner_supervisor_id, "supervisor-one")
        self.assertEqual(
            run.state.owner_process_start_identity, "owner-start-token"
        )

        self.tasks.update_run(
            task.state.id, run.state.run_id, pid=456, status=RunStatus.RUNNING
        )
        state, finished, resolved = self.tasks.finish_run(
            task.state.id,
            run.state.run_id,
            ExecutionResult(True, "fake", 0, stdout="done"),
            task_status=TaskStatus.SUCCEEDED,
        )
        self.assertEqual(resolved, TaskStatus.SUCCEEDED)
        self.assertEqual(state.state.status, TaskStatus.SUCCEEDED)
        self.assertEqual(finished.state.status, RunStatus.SUCCEEDED)
        self.assertEqual(len(list(self.tasks.iter_runs(task.state.id))), 1)

    def test_old_v1_state_missing_supervisor_fields_is_readable(self):
        task = self.tasks.create_task("work")
        task.state_path.write_text(
            '{"id": "%s", "project": "demo", "status": "queued"}\n'
            % task.state.id,
            encoding="utf-8",
        )
        restored = self.tasks.get_task(task.state.id).state
        self.assertEqual(restored.retry_count, 0)
        self.assertIsNone(restored.active_run_id)

        run = self.tasks.begin_run(task.state.id, "fake")[1]
        run.state_path.write_text(
            '{"run_id": "%s", "task_id": "%s", "attempt": 1, '
            '"agent": "fake", "status": "running"}\n'
            % (run.state.run_id, task.state.id),
            encoding="utf-8",
        )
        restored_run = self.tasks.get_run(task.state.id, run.state.run_id).state
        self.assertIsNone(restored_run.owner_supervisor_id)
        self.assertIsNone(restored_run.process_start_identity)

    def test_run_finalization_is_idempotent_and_delivery_link_is_durable(self):
        task = self.tasks.create_task("work", agent="fake")
        _, run = self.tasks.begin_run(task.state.id, "fake")
        success = ExecutionResult(True, "fake", 0, stdout="done")

        first = self.tasks.finish_run(
            task.state.id,
            run.state.run_id,
            success,
            task_status=TaskStatus.SUCCEEDED,
        )
        second = self.tasks.finish_run(
            task.state.id,
            run.state.run_id,
            ExecutionResult(False, "fake", 1, stderr="late failure"),
            task_status=TaskStatus.FAILED,
        )

        self.assertEqual(first[2], TaskStatus.SUCCEEDED)
        self.assertEqual(second[2], TaskStatus.SUCCEEDED)
        finalized = self.tasks.get_run(task.state.id, run.state.run_id).state
        self.assertEqual(finalized.requested_outcome, "succeeded")
        self.assertEqual(finalized.effective_outcome, "succeeded")
        event_id = self.tasks.claim_terminal_event(task.state.id, run.state.run_id)
        self.assertTrue(event_id.startswith("event_"))
        self.assertEqual(
            self.tasks.claim_terminal_event(task.state.id, run.state.run_id),
            event_id,
        )
        OutboxStore(self.project).mark_delivered(event_id)
        self.tasks.mark_terminal_event_delivered(
            task.state.id, run.state.run_id, event_id
        )
        self.assertIsNone(
            self.tasks.claim_terminal_event(task.state.id, run.state.run_id)
        )

    def test_cancel_request_wins_success_and_failure_finalization(self):
        for execution, requested in (
            (ExecutionResult(True, "fake", 0), TaskStatus.SUCCEEDED),
            (ExecutionResult(False, "fake", 1), TaskStatus.FAILED),
        ):
            task = self.tasks.create_task("work", agent="fake")
            _, run = self.tasks.begin_run(task.state.id, "fake")
            self.tasks.request_cancel(task.state.id)

            finished = self.tasks.finish_run(
                task.state.id,
                run.state.run_id,
                execution,
                task_status=requested,
            )

            self.assertEqual(finished[2], TaskStatus.CANCELLED)
            self.assertEqual(finished[1].state.effective_outcome, "cancelled")
            self.assertEqual(
                finished[1].state.finalization_reason, "cancel_request_won"
            )

    def test_late_orphan_result_cannot_finalize_a_new_active_run(self):
        task = self.tasks.create_task("work", agent="fake")
        _, expired = self.tasks.begin_run(task.state.id, "fake")
        self.tasks.recover_orphan(
            task.state.id,
            policy="blocked",
            max_retries=0,
            retry_delay_seconds=0,
        )
        self.tasks.resume(task.state.id)
        _, current = self.tasks.begin_run(task.state.id, "fake")

        with self.assertRaisesRegex(InvalidTaskTransition, "no longer active"):
            self.tasks.finish_run(
                task.state.id,
                expired.state.run_id,
                ExecutionResult(True, "fake", 0, stdout="late success"),
                task_status=TaskStatus.SUCCEEDED,
            )

        active = self.tasks.get_task(task.state.id).state
        self.assertEqual(active.status, TaskStatus.RUNNING)
        self.assertEqual(active.active_run_id, current.state.run_id)
        self.assertEqual(
            self.tasks.get_run(task.state.id, expired.state.run_id).state.status,
            RunStatus.ORPHANED,
        )
        self.assertEqual(OutboxStore(self.project).scan()[0], [])

        finished = self.tasks.finish_run(
            task.state.id,
            current.state.run_id,
            ExecutionResult(True, "fake", 0, stdout="current success"),
            task_status=TaskStatus.SUCCEEDED,
        )
        self.assertEqual(finished[2], TaskStatus.SUCCEEDED)
        self.assertEqual(
            self.tasks.get_task(task.state.id).state.result,
            "current success",
        )


if __name__ == "__main__":
    unittest.main()
