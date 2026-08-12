import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from virtuoso.core.events import EventDispatcher, TASK_COMPLETED
from virtuoso.core.models import ExecutionResult, TaskStatus
from virtuoso.core.outbox import EventOutboxReconciler
from virtuoso.storage.audit import AuditLogger, read_audit_log
from virtuoso.storage.outbox import OutboxRecord, OutboxStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore


class EventOutboxTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.project = ProjectStore.from_name(
            Path(self.temporary.name) / "projects", "demo"
        )
        self.tasks = TaskStore(self.project)
        self.outbox = OutboxStore(self.project)

    def tearDown(self):
        self.temporary.cleanup()

    def dispatcher(self):
        dispatcher = EventDispatcher()
        AuditLogger(self.project.log_path, "demo").subscribe(
            dispatcher, ["task.completed", "task.failed", "task.cancelled"]
        )
        return dispatcher

    def finalize_success(self):
        task = self.tasks.create_task("work", agent="fake")
        _, run = self.tasks.begin_run(task.state.id, "fake")
        _, finished, _ = self.tasks.finish_run(
            task.state.id,
            run.state.run_id,
            ExecutionResult(True, "fake", 0, stdout="secret output not persisted"),
            task_status=TaskStatus.SUCCEEDED,
            terminal_event_id=f"event_{task.state.id[-32:]}",
            critical_handlers_completed=True,
        )
        return task, finished

    def terminal_audit(self, event_id):
        return [
            item
            for item in read_audit_log(self.project.log_path)
            if item.get("event_id") == event_id
        ]

    def test_terminal_finalization_creates_minimal_pending_outbox(self):
        task, run = self.finalize_success()

        record = self.outbox.get(run.state.terminal_event_id)

        self.assertEqual(record.schema_version, 1)
        self.assertEqual(record.delivery_status, "pending")
        self.assertEqual(record.event_name, "task.completed")
        self.assertEqual(record.task_id, task.state.id)
        self.assertEqual(record.run_id, run.state.run_id)
        self.assertNotIn("stdout", record.payload)
        self.assertNotIn("stderr", record.payload)

    def test_duplicate_creation_is_idempotent_and_collision_is_rejected(self):
        _, run = self.finalize_success()
        original = self.outbox.get(run.state.terminal_event_id)

        duplicate = self.outbox.create(original)

        self.assertEqual(duplicate.event_id, original.event_id)
        conflicting = OutboxRecord(
            **{
                **original.to_dict(),
                "task_id": "different-task",
            }
        )
        with self.assertRaisesRegex(ValueError, "collision"):
            self.outbox.create(conflicting)

    def test_delivery_marks_delivered_and_restart_does_not_redispatch(self):
        _, run = self.finalize_success()
        calls = []
        dispatcher = self.dispatcher()
        dispatcher.subscribe(
            TASK_COMPLETED,
            lambda event: calls.append(event.event_id),
            name="observer",
        )
        reconciler = EventOutboxReconciler(
            self.tasks, dispatcher, retry_seconds=0
        )

        first = reconciler.reconcile(force=True)
        second = reconciler.reconcile(force=True)

        record = self.outbox.get(run.state.terminal_event_id)
        self.assertEqual(first.delivered, 1)
        self.assertEqual(second.attempted, 0)
        self.assertEqual(record.delivery_status, "delivered")
        self.assertEqual(record.delivery_attempts, 1)
        self.assertEqual(calls, [record.event_id])
        self.assertEqual(len(self.terminal_audit(record.event_id)), 1)

    def test_missing_outbox_is_rebuilt_from_terminal_run(self):
        task = self.tasks.create_task("work", agent="fake")
        _, run = self.tasks.begin_run(task.state.id, "fake")
        with patch.object(
            OutboxStore,
            "create",
            side_effect=OSError("simulated crash before outbox write"),
        ):
            with self.assertLogs("virtuoso.storage.task_store", level="ERROR"):
                _, finished, _ = self.tasks.finish_run(
                    task.state.id,
                    run.state.run_id,
                    ExecutionResult(True, "fake", 0),
                    task_status=TaskStatus.SUCCEEDED,
                )
        event_id = finished.state.terminal_event_id
        self.assertFalse((self.project.outbox_dir / f"{event_id}.json").exists())

        result = EventOutboxReconciler(
            self.tasks, self.dispatcher(), retry_seconds=0
        ).reconcile(force=True)

        self.assertEqual(result.rebuilt, 1)
        self.assertEqual(self.outbox.get(event_id).delivery_status, "delivered")
        self.assertEqual(len(self.terminal_audit(event_id)), 1)

    def test_older_run_without_event_name_reconstructs_from_outcome(self):
        task, run = self.finalize_success()
        event_id = run.state.terminal_event_id
        (self.project.outbox_dir / f"{event_id}.json").unlink()
        state = self.tasks.get_run(task.state.id, run.state.run_id).state
        state.terminal_event_name = None
        run.state_path.write_text(
            json.dumps(state.to_dict()), encoding="utf-8"
        )

        result = EventOutboxReconciler(
            self.tasks, self.dispatcher(), retry_seconds=0
        ).reconcile(force=True)

        self.assertEqual(result.rebuilt, 1)
        rebuilt = self.outbox.get(event_id)
        self.assertEqual(rebuilt.event_name, "task.completed")

    def test_audit_append_then_crash_before_delivered_flag_is_deduplicated(self):
        _, run = self.finalize_success()
        reconciler = EventOutboxReconciler(
            self.tasks, self.dispatcher(), retry_seconds=0
        )
        event_id = run.state.terminal_event_id
        with patch.object(
            reconciler.outbox,
            "mark_delivered",
            side_effect=OSError("simulated crash after audit"),
        ):
            with self.assertRaisesRegex(OSError, "after audit"):
                reconciler.deliver(event_id)
        self.assertEqual(len(self.terminal_audit(event_id)), 1)

        restarted = EventOutboxReconciler(
            self.tasks, self.dispatcher(), retry_seconds=0
        )
        self.assertTrue(restarted.deliver(event_id))

        self.assertEqual(len(self.terminal_audit(event_id)), 1)
        self.assertEqual(self.outbox.get(event_id).delivery_status, "delivered")
        self.assertEqual(self.outbox.get(event_id).delivery_attempts, 2)

    def test_audit_failure_stays_pending_then_retry_succeeds(self):
        _, run = self.finalize_success()
        dispatcher = EventDispatcher()
        audit = AuditLogger(self.project.log_path, "demo")
        failures = [True]

        def flaky_audit(event):
            if failures:
                failures.pop()
                raise OSError("audit unavailable")
            return audit(event)

        dispatcher.subscribe(
            TASK_COMPLETED, flaky_audit, name="audit-jsonl"
        )
        reconciler = EventOutboxReconciler(
            self.tasks, dispatcher, retry_seconds=60
        )

        self.assertFalse(reconciler.deliver(run.state.terminal_event_id))
        pending = self.outbox.get(run.state.terminal_event_id)
        self.assertEqual(pending.delivery_status, "pending")
        self.assertEqual(pending.delivery_attempts, 1)
        self.assertIn("audit unavailable", pending.last_error)
        self.assertEqual(reconciler.reconcile().attempted, 0)
        self.assertTrue(reconciler.deliver(run.state.terminal_event_id))
        self.assertEqual(
            self.outbox.get(run.state.terminal_event_id).delivery_status,
            "delivered",
        )

    def test_critical_failure_retries_but_noncritical_failure_does_not_block(self):
        _, run = self.finalize_success()
        record = self.outbox.get(run.state.terminal_event_id)
        record.critical_handlers_completed = False
        (self.project.outbox_dir / f"{record.event_id}.json").write_text(
            json.dumps(record.to_dict()), encoding="utf-8"
        )
        dispatcher = self.dispatcher()
        critical_failures = [True]

        def critical(event):
            if critical_failures:
                critical_failures.pop()
                raise RuntimeError("critical unavailable")

        dispatcher.subscribe(
            TASK_COMPLETED, critical, critical=True, name="critical"
        )
        dispatcher.subscribe(
            TASK_COMPLETED,
            lambda event: 1 / 0,
            critical=False,
            name="best-effort",
        )
        reconciler = EventOutboxReconciler(
            self.tasks, dispatcher, retry_seconds=0
        )

        with self.assertLogs("virtuoso.core.events", level="ERROR"):
            self.assertFalse(reconciler.deliver(record.event_id))
        self.assertEqual(self.outbox.get(record.event_id).delivery_status, "pending")
        with self.assertLogs("virtuoso.core.events", level="ERROR"):
            self.assertTrue(reconciler.deliver(record.event_id))

        delivered = self.outbox.get(record.event_id)
        self.assertEqual(delivered.delivery_status, "delivered")
        self.assertIn("best-effort", delivered.last_error)
        self.assertEqual(len(self.terminal_audit(record.event_id)), 1)

    def test_corrupt_outbox_record_is_visible_and_not_rewritten(self):
        _, run = self.finalize_success()
        source = self.project.outbox_dir / f"{run.state.terminal_event_id}.json"
        original = "{broken\n"
        source.write_text(original, encoding="utf-8")

        result = EventOutboxReconciler(
            self.tasks, self.dispatcher(), retry_seconds=0
        ).reconcile(force=True)

        self.assertTrue(result.issues)
        self.assertTrue(
            all(item.record_type == "outbox_event" for item in result.issues)
        )
        self.assertEqual(source.read_text(encoding="utf-8"), original)

    def test_partial_task_run_finalization_is_visible_not_reconstructed(self):
        task = self.tasks.create_task("work", agent="fake")
        _, run = self.tasks.begin_run(task.state.id, "fake")
        state = self.tasks.get_run(task.state.id, run.state.run_id).state
        state.effective_outcome = TaskStatus.SUCCEEDED.value
        state.terminal_event_id = "event_partial_finalization"
        state.terminal_event_name = "task.completed"
        run.state_path.write_text(
            json.dumps(state.to_dict()), encoding="utf-8"
        )
        original_task = self.tasks.get_task(task.state.id).state_path.read_text(
            encoding="utf-8"
        )

        result = EventOutboxReconciler(
            self.tasks, self.dispatcher(), retry_seconds=0
        ).reconcile(force=True)

        self.assertEqual(result.rebuilt, 0)
        self.assertEqual(result.issues[0].record_type, "outbox_link")
        self.assertFalse(
            (self.project.outbox_dir / "event_partial_finalization.json").exists()
        )
        self.assertEqual(
            self.tasks.get_task(task.state.id).state_path.read_text(encoding="utf-8"),
            original_task,
        )


if __name__ == "__main__":
    unittest.main()
