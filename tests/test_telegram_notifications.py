"""Telegram notifications from project outboxes (#218).

Real outbox and ledger files in a temporary projects root; the service is a
stub for project listing and authorization, and the Telegram send is a fake
coroutine, so no bot token or network is used.
"""

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from virtuoso.configuration import Settings
from virtuoso.gateways import telegram, telegram_notifications as notifications
from virtuoso.gateways.telegram_notifications import (
    MAX_SEND_ATTEMPTS,
    NotificationLedger,
    format_notification,
    notify_once,
)
from virtuoso.storage.outbox import OutboxRecord, OutboxStore
from virtuoso.storage.project_store import ProjectStore

PRINCIPAL = SimpleNamespace(principal_id="telegram:4242")


def _iso(offset_seconds=0.0):
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).isoformat()


def _record(event_id, event_name="task.completed", *, project="demo", created_at=None,
            task_id="task_1", agent="claude-code", payload=None):
    return OutboxRecord(
        1, event_id, event_name, "task", project, task_id, "run_1", agent,
        created_at or _iso(5),
        payload if payload is not None else {"attempt": 1, "status": "succeeded"},
    )


class FakeSender:
    def __init__(self, failures=0):
        self.messages = []
        self.failures = failures

    async def __call__(self, text):
        if self.failures:
            self.failures -= 1
            raise ConnectionError("network down")
        self.messages.append(text)


class NotificationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.allowed = {"demo", "other"}
        self.service = SimpleNamespace(
            projects_root=self.root,
            list_projects=lambda: sorted(self.allowed | {"hidden"}),
            can=lambda principal, capability, project: project in self.allowed,
        )
        self.ledger = NotificationLedger.for_projects_root(self.root)

    def add(self, record):
        OutboxStore(ProjectStore.from_name(self.root, record.project)).create(record)

    def poll(self, sender):
        return asyncio.run(notify_once(self.service, PRINCIPAL, self.ledger, sender))

    def start_cursor(self):
        self.ledger.cursor()

    def test_first_poll_sets_cursor_and_skips_backlog(self):
        self.add(_record("event_old", created_at=_iso(-3600)))
        sender = FakeSender()
        self.assertEqual(self.poll(sender), 0)
        self.assertEqual(sender.messages, [])
        cursor = json.loads((self.ledger.root / "cursor.json").read_text())
        self.assertIn("since", cursor)

    def test_new_event_is_sent_once_across_polls_and_restarts(self):
        self.start_cursor()
        self.add(_record("event_new"))
        sender = FakeSender()
        self.assertEqual(self.poll(sender), 1)
        self.assertEqual(self.poll(sender), 0)
        restarted = NotificationLedger.for_projects_root(self.root)
        self.assertEqual(
            asyncio.run(notify_once(self.service, PRINCIPAL, restarted, sender)), 0
        )
        self.assertEqual(len(sender.messages), 1)
        self.assertIn("/review task_1", sender.messages[0])

    def test_only_notified_events_and_readable_projects(self):
        self.start_cursor()
        self.add(_record("event_accepted", "review.accepted"))
        self.add(_record("event_hidden", project="hidden"))
        self.add(_record("event_failed", "task.failed", project="other",
                         payload={"attempt": 2, "status": "failed", "error_type": "timeout"}))
        sender = FakeSender()
        self.assertEqual(self.poll(sender), 1)
        self.assertIn("❌ Görev başarısız", sender.messages[0])
        self.assertIn("hata: timeout", sender.messages[0])

    def test_failed_send_is_retried_then_given_up(self):
        self.start_cursor()
        self.add(_record("event_retry"))
        sender = FakeSender(failures=1)
        self.assertEqual(self.poll(sender), 0)
        marker = json.loads((self.ledger.root / "event_retry.json").read_text())
        self.assertEqual((marker["status"], marker["last_error"]), ("failed", "ConnectionError"))
        self.assertEqual(self.poll(sender), 1)
        self.assertEqual(len(sender.messages), 1)

        self.add(_record("event_down"))
        always = FakeSender(failures=MAX_SEND_ATTEMPTS + 3)
        for _ in range(MAX_SEND_ATTEMPTS + 2):
            self.poll(always)
        marker = json.loads((self.ledger.root / "event_down.json").read_text())
        self.assertEqual(marker["attempts"], MAX_SEND_ATTEMPTS)
        self.assertEqual(always.failures, 3)

    def test_claim_without_result_is_never_resent(self):
        self.start_cursor()
        self.add(_record("event_crash"))
        self.assertTrue(self.ledger.claim("event_crash"))
        sender = FakeSender()
        self.assertEqual(self.poll(sender), 0)
        self.assertEqual(sender.messages, [])

    def test_damaged_cursor_does_not_send_backlog(self):
        self.ledger.root.mkdir(parents=True)
        (self.ledger.root / "cursor.json").write_text("{not json")
        self.add(_record("event_old", created_at=_iso(-60)))
        sender = FakeSender()
        self.assertEqual(self.poll(sender), 0)

    def test_message_is_redacted_and_bounded(self):
        secret = "ghp_" + "a" * 36
        text = format_notification(_record(
            "event_x", "task.failed",
            payload={"attempt": 1, "status": "failed", "error_type": secret + " " + "x" * 500},
        ))
        self.assertNotIn(secret, text)
        self.assertLess(max(len(line) for line in text.splitlines()), 200)

    def test_plan_event_points_to_planstatus(self):
        text = format_notification(_record(
            "event_plan", "plan.blocked", task_id="goal_1",
            payload={"goal_id": "goal_1", "result": "blocked"},
        ))
        self.assertIn("⛔ Plan engellendi", text)
        self.assertIn("/planstatus goal_1", text)


class SettingsAndWiringTests(unittest.TestCase):
    def test_notifications_default_off_and_parse_on(self):
        with tempfile.TemporaryDirectory() as temp:
            base = {"VIRTUOSO_REPOSITORY_ROOT": temp, "VIRTUOSO_PROJECTS_ROOT": temp}
            self.assertFalse(Settings.from_environment(base).telegram_notifications)
            enabled = Settings.from_environment(
                {**base, "VIRTUOSO_TELEGRAM_NOTIFICATIONS": "on"}
            )
            self.assertTrue(enabled.telegram_notifications)
        self.assertNotIn("review.accepted", notifications.NOTIFIED_EVENTS)

    def test_build_application_registers_hooks_only_when_enabled(self):
        service = SimpleNamespace(projects_root=Path("/nonexistent"))
        for enabled in (False, True):
            settings = SimpleNamespace(
                telegram_token="123456:" + "A" * 35, allowed_user_id=4242,
                telegram_notifications=enabled,
            )
            application = telegram.build_application(settings=settings, service=service)
            self.assertEqual(application.post_init is not None, enabled)
            self.assertEqual(application.post_shutdown is not None, enabled)

    def test_start_sends_to_operator_and_stop_cancels_loop(self):
        with tempfile.TemporaryDirectory() as temp:
            authorization = mock.Mock(name="authorization")
            authorization.resolve_principal.return_value = PRINCIPAL
            service = SimpleNamespace(
                projects_root=Path(temp), authorization=authorization,
                list_projects=lambda: [], can=lambda *_: True,
            )
            bot = SimpleNamespace(send_message=mock.AsyncMock())
            application = SimpleNamespace(
                bot=bot,
                bot_data={"settings": SimpleNamespace(allowed_user_id=4242),
                          "coordination": service},
            )
            sent = {}

            async def fake_loop(_service, principal, _ledger, send_text):
                sent["principal"] = principal
                await send_text("merhaba")
                await asyncio.sleep(3600)

            async def scenario():
                with mock.patch.object(telegram, "notification_loop", fake_loop):
                    await telegram._start_notifications(application)
                    await asyncio.sleep(0)
                    await telegram._stop_notifications(application)
                    await telegram._stop_notifications(application)

            asyncio.run(scenario())
        bot.send_message.assert_awaited_once_with(chat_id=4242, text="merhaba")
        self.assertIs(sent["principal"], PRINCIPAL)
        self.assertNotIn(telegram.NOTIFICATION_TASK_KEY, application.bot_data)


class LoopAndLedgerEdgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ledger = NotificationLedger.for_projects_root(self.root)

    def test_loop_survives_a_failed_poll_and_stops_on_cancel(self):
        calls = []

        async def flaky(*_args):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("disk")
            if len(calls) == 3:
                raise asyncio.CancelledError

        async def scenario():
            with mock.patch.object(notifications, "notify_once", flaky):
                await notifications.notification_loop(
                    None, PRINCIPAL, self.ledger, FakeSender(), interval=0
                )

        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(scenario())
        self.assertEqual(len(calls), 3)

    def test_failing_project_scan_is_skipped(self):
        def can(*_args):
            raise OSError("unreadable")

        service = SimpleNamespace(projects_root=self.root, list_projects=lambda: ["demo"], can=can)
        self.assertEqual(notifications.collect_pending(service, PRINCIPAL, self.ledger), [])

    def test_unreadable_or_foreign_marker_is_settled_and_not_claimed(self):
        self.ledger.root.mkdir(parents=True)
        (self.ledger.root / "event_bad.json").write_text("[]")
        self.assertTrue(self.ledger.is_settled("event_bad"))
        self.assertFalse(self.ledger.claim("event_bad"))
        self.assertFalse(self.ledger.is_settled("event_none"))
        with self.assertRaises(ValueError):
            self.ledger.claim("../escape")

    def test_mark_sent_without_claim_record_and_naive_timestamps(self):
        self.ledger.mark_sent("event_lone")
        marker = json.loads((self.ledger.root / "event_lone.json").read_text())
        self.assertEqual(marker["status"], "sent")
        self.assertNotIn("last_error", marker)
        self.assertIsNone(notifications._parse_time("not a time"))
        self.assertIsNone(notifications._parse_time(None))
        self.assertEqual(
            notifications._parse_time("2026-12-07T10:00:00").tzinfo, timezone.utc
        )
        self.assertEqual(notifications._field(""), "-")
        self.assertIn("ℹ️", format_notification(_record("event_u", "plan.other")))


if __name__ == "__main__":
    unittest.main()
