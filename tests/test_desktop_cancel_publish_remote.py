"""Desktop publish proposal and remote proposal cancellation (#88).

The daemon is a ``MagicMock(spec=DesktopApiClient)`` or a mocked
CoordinationService; nothing reaches a remote.
"""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import env_guards  # noqa: E402
from qt_cleanup import dispose_widget  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtWidgets import QApplication, QDialog, QMessageBox  # noqa: E402

from virtuoso.configuration import Settings  # noqa: E402
from virtuoso.core.authorization import Capability  # noqa: E402
from virtuoso.core.task_service import CoordinationService  # noqa: E402
from virtuoso.ui.desktop.api_client import DesktopApiClient  # noqa: E402
from virtuoso.ui.desktop.dialogs import (  # noqa: E402
    RemoteCancelDialog,
    RemoteDeliveryDialog,
    remote_cancel_target,
)
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow  # noqa: E402
from web_legacy_fixture import legacy_create_app as create_app  # noqa: E402

SECRET = "ghp_" + "C" * 36
ALL = {"propose": True, "preflight": True, "deliver": True, "pr_propose": True, "pr_create": True}


def view(deliveries=(), prs=(), can=None):
    return {"enabled": True, "github_pr_enabled": True, "can": dict(ALL if can is None else can),
            "deliveries": list(deliveries), "pull_requests": list(prs)}


def delivery(status, delivery_id="d1", created="2026-12-01T00:00:00"):
    return {"delivery_id": delivery_id, "source_publish_id": "pub1", "status": status,
            "created_at": created}


def pr(status, pr_id="pr1"):
    return {"pr_record_id": pr_id, "delivery_id": "d1", "status": status,
            "created_at": "2026-12-01T00:01:00"}


class TaskDetailFlagTests(unittest.TestCase):
    def endpoint(self, *, status, allowed):
        service = MagicMock(spec=CoordinationService)
        service.authorization = MagicMock()
        service.get_read_only_report.return_value = None
        service.get_task.return_value.to_dict.return_value = {
            "publish": {"publish_id": "pub1", "status": status} if status else None,
        }
        service.can.side_effect = lambda principal, capability, project=None: (
            capability == Capability.PUBLISH_CANCEL and allowed
        )
        app = create_app(settings=Settings.from_environment(), service=service)
        return next(
            route.endpoint for route in app.routes
            if getattr(route, "path", "") == "/tasks/{project}/{task_id}"
        )

    def test_flag_needs_permission_and_cancellable_status(self):
        cases = [
            ("proposed", True, True), ("ready", True, True), ("conflicted", True, True),
            ("validation_failed", True, True), ("failed", True, True),
            ("authorized", True, False), ("published", True, False),
            ("cancelled", True, False), (None, True, False), ("ready", False, False),
        ]
        for status, allowed, expected in cases:
            payload = self.endpoint(status=status, allowed=allowed)("demo", "task_1")
            self.assertIs(payload["can_cancel_publish"], expected, (status, allowed))


class CancelClientTests(unittest.TestCase):
    def setUp(self):
        self.client = DesktopApiClient("http://127.0.0.1:8000")
        self.client.request = MagicMock(return_value={"status": "cancelled", "x": 1})

    def test_cancel_publish_path(self):
        self.client.cancel_publish("demo", "task_1", "pub1")
        self.client.request.assert_called_with("POST", "/publishes/demo/task_1/pub1/cancel", data={})

    def test_cancel_remote_record_paths_and_reason(self):
        result = self.client.cancel_remote_record("my proj", "delivery", "d/1", "  stale  ")
        self.client.request.assert_called_with(
            "POST", "/remote/my%20proj/deliveries/d%2F1/cancel", data={"reason": "stale"})
        self.assertEqual(result, {"status": "cancelled"})
        self.client.cancel_remote_record("demo", "pr", "pr1", "wrong target")
        self.client.request.assert_called_with(
            "POST", "/remote/demo/pull-requests/pr1/cancel", data={"reason": "wrong target"})
        self.client.request.return_value = None
        self.assertEqual(self.client.cancel_remote_record("demo", "pr", "pr1", "r"),
                         {"status": "unknown"})

    def test_cancel_remote_record_refuses_bad_input(self):
        limit = DesktopApiClient.REMOTE_CANCEL_REASON_MAX_CHARS
        for args in (
            ("demo", "push", "d1", "r"), ("demo", "delivery", "", "r"),
            ("demo", "delivery", "d1", "   "), ("demo", "delivery", "d1", "x" * (limit + 1)),
        ):
            with self.assertRaises(ValueError):
                self.client.cancel_remote_record(*args)
        self.client.request.assert_not_called()


class RemoteCancelDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def test_target_follows_status_and_permission(self):
        cases = [
            (view(), None),
            (view([delivery("proposed")]), ("delivery", "d1")),
            (view([delivery("ready")]), ("delivery", "d1")),
            (view([delivery("ready")], can={"propose": False}), None),
            (view([delivery("failed")]), None),
            (view([delivery("cancelled")]), None),
            (view([delivery("pushed")]), None),
            (view([delivery("pushed")], [pr("proposed")]), ("pr", "pr1")),
            (view([delivery("pushed")], [pr("ready")]), ("pr", "pr1")),
            (view([delivery("pushed")], [pr("ready")], can={"pr_propose": False}), None),
            (view([delivery("pushed")], [pr("created")]), None),
        ]
        for state, expected in cases:
            target = remote_cancel_target(state, "pub1")
            got = (target["kind"], target["subject_id"]) if target else None
            self.assertEqual(got, expected, state)
        self.assertIsNone(remote_cancel_target(None, "pub1"))
        self.assertIsNone(remote_cancel_target(view([delivery("ready")]), "pub_other"))

    def test_reason_dialog_requires_bounded_reason(self):
        dialog = RemoteCancelDialog("teslim önerisi d1")
        self.addCleanup(dispose_widget, dialog)
        self.assertFalse(dialog.confirm_btn.isEnabled())
        dialog.accept()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        dialog.reason_input.setPlainText("x" * (DesktopApiClient.REMOTE_CANCEL_REASON_MAX_CHARS + 1))
        self.assertFalse(dialog.confirm_btn.isEnabled())
        dialog.reason_input.setPlainText("  wrong branch ")
        self.assertTrue(dialog.confirm_btn.isEnabled())
        self.assertEqual(dialog.get_reason(), "wrong branch")
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.Accepted)

    def remote_dialog(self, state):
        dialog = RemoteDeliveryDialog("proj1", "task_1", "pub1", state)
        self.addCleanup(dispose_widget, dialog)
        emitted = []
        dialog.cancel_requested.connect(lambda *args: emitted.append(args))
        return dialog, emitted

    @patch("virtuoso.ui.desktop.dialogs.RemoteCancelDialog")
    def test_delivery_dialog_emits_cancel_with_reason(self, mock_cancel):
        dialog, emitted = self.remote_dialog(view([delivery("ready")]))
        self.assertTrue(dialog.btn_cancel_proposal.isEnabled())
        mock_cancel.return_value.exec.return_value = QDialog.Rejected
        dialog.btn_cancel_proposal.click()
        self.assertEqual(emitted, [])
        mock_cancel.return_value.exec.return_value = QDialog.Accepted
        mock_cancel.return_value.get_reason.return_value = "stale"
        dialog.btn_cancel_proposal.click()
        self.assertEqual(emitted, [("delivery", "d1", "stale")])
        self.assertIn("d1", mock_cancel.call_args[0][0])
        dialog.set_busy(True)
        self.assertFalse(dialog.btn_cancel_proposal.isEnabled())
        dialog._on_cancel_clicked()
        self.assertEqual(len(emitted), 1)

    def test_delivery_dialog_without_target_disables_cancel(self):
        dialog, emitted = self.remote_dialog(view([delivery("pushed")], [pr("created")]))
        self.assertFalse(dialog.btn_cancel_proposal.isEnabled())
        dialog._on_cancel_clicked()
        self.assertEqual(emitted, [])


class CancelMainWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.client = MagicMock(spec=DesktopApiClient)
        self.client.is_uds = False
        self.client.base_url = "http://127.0.0.1:8000"
        self.client.socket_path = None
        self.client.list_projects.return_value = []
        self.client.list_tasks.return_value = []
        self.window = VirtuosoMainWindow(api_client=self.client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, self.window)
        self.window.selected_project, self.window.selected_task_id = "proj1", "task_1"
        self.window.refresh_all = MagicMock()

    def drain(self):
        for _ in range(3):
            self.window.thread_pool.waitForDone(5000)
            self.app.processEvents()

    def test_publish_cancel_action_follows_daemon_flag(self):
        window = self.window
        publish = {"publish_id": "pub1", "status": "ready"}
        for detail, enabled in (
            ({"publish": publish, "can_cancel_publish": True}, True),
            ({"publish": publish, "can_cancel_publish": False}, False),
            ({"publish": publish}, False),
            ({"publish": None, "can_cancel_publish": True}, False),
        ):
            window._apply_publish_cancel_action(detail, "proj1", "task_1")
            self.assertEqual(window.act_cancel_publish.isEnabled(), enabled, detail)

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.information")
    @patch("virtuoso.ui.desktop.main_window.QMessageBox.question")
    def test_publish_cancel_asks_then_cancels(self, mock_question, mock_info):
        window = self.window
        window._apply_publish_cancel_action(
            {"publish": {"publish_id": "pub1", "status": "ready"}, "can_cancel_publish": True},
            "proj1", "task_1")
        mock_question.return_value = QMessageBox.No
        window.act_cancel_publish.trigger()
        self.drain()
        self.client.cancel_publish.assert_not_called()
        mock_question.return_value = QMessageBox.Yes
        window.act_cancel_publish.trigger()
        self.drain()
        self.client.cancel_publish.assert_called_once_with("proj1", "task_1", "pub1")
        mock_info.assert_called_once()
        window.refresh_all.assert_called_once()
        # A deselected task is not cancelled.
        window.selected_task_id = "task_other"
        window._cancel_publish()
        self.drain()
        self.assertEqual(self.client.cancel_publish.call_count, 1)

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    @patch("virtuoso.ui.desktop.main_window.QMessageBox.question")
    def test_publish_cancel_error_is_redacted(self, mock_question, mock_critical):
        window = self.window
        window._apply_publish_cancel_action(
            {"publish": {"publish_id": "pub1", "status": "ready"}, "can_cancel_publish": True},
            "proj1", "task_1")
        mock_question.return_value = QMessageBox.Yes
        self.client.cancel_publish.side_effect = RuntimeError(f"denied {SECRET}")
        window._cancel_publish()
        self.drain()
        message = mock_critical.call_args[0][2]
        self.assertIn("denied", message)
        self.assertNotIn(SECRET, message)

    def test_remote_cancel_runs_and_refreshes_dialog(self):
        window = self.window
        window._apply_remote_delivery_action(
            {"publish": {"publish_id": "pub1", "status": "published"}}, "proj1", "task_1")
        target = ("proj1", "task_1", "pub1")
        dialog = MagicMock()
        window._remote_dialog = dialog
        state = view([delivery("cancelled")])
        self.client.cancel_remote_record.return_value = {"status": "cancelled"}
        self.client.get_remote_delivery_state.return_value = state
        messages = []
        window.status_bar.showMessage = lambda text, *args: messages.append(text)
        window._run_remote_cancel(target, "delivery", "d1", "stale")
        self.drain()
        self.client.cancel_remote_record.assert_called_once_with("proj1", "delivery", "d1", "stale")
        dialog.set_busy.assert_any_call(True)
        dialog.set_state.assert_called_with(state)
        self.assertTrue(any("cancel_delivery: cancelled" in text for text in messages))

        # Deselected task or closed dialog: nothing is cancelled.
        self.client.cancel_remote_record.reset_mock()
        window.selected_task_id = "task_other"
        window._run_remote_cancel(target, "delivery", "d1", "stale")
        window.selected_task_id = "task_1"
        window._remote_dialog = None
        window._run_remote_cancel(target, "delivery", "d1", "stale")
        self.drain()
        self.client.cancel_remote_record.assert_not_called()

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    def test_remote_cancel_failure_is_redacted(self, mock_critical):
        window = self.window
        window._apply_remote_delivery_action(
            {"publish": {"publish_id": "pub1", "status": "published"}}, "proj1", "task_1")
        window._remote_dialog = MagicMock()
        self.client.cancel_remote_record.side_effect = RuntimeError(f"409 {SECRET}")
        self.client.get_remote_delivery_state.return_value = view()
        window._run_remote_cancel(("proj1", "task_1", "pub1"), "pr", "pr1", "r")
        self.drain()
        message = mock_critical.call_args[0][2]
        self.assertNotIn(SECRET, message)

    @patch("virtuoso.ui.desktop.main_window.RemoteDeliveryDialog")
    def test_dialog_cancel_signal_is_wired(self, mock_dialog):
        window = self.window
        window._apply_remote_delivery_action(
            {"publish": {"publish_id": "pub1", "status": "published"}}, "proj1", "task_1")
        window._on_remote_state_for_dialog(("proj1", "task_1", "pub1"), view())
        mock_dialog.return_value.cancel_requested.connect.assert_called_once()


if __name__ == "__main__":
    unittest.main()
