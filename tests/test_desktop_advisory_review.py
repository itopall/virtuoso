"""Desktop advisory review evidence and trigger (#88).

The daemon is a ``MagicMock(spec=DesktopApiClient)`` or a mocked
CoordinationService; no reviewer runs here (see test_advisory_reviewer.py).
"""

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import env_guards  # noqa: E402
from qt_cleanup import dispose_widget  # noqa: E402

env_guards.require_pyside6_module()

from fastapi import HTTPException  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from virtuoso.configuration import Settings  # noqa: E402
from virtuoso.core.authorization import AuthorizationDenied  # noqa: E402
from virtuoso.core.task_service import CoordinationService  # noqa: E402
from virtuoso.gateways.web import (  # noqa: E402
    ADVISORY_VIEW_MAX_FINDINGS,
    ADVISORY_VIEW_MAX_SUGGESTIONS,
    ADVISORY_VIEW_SUMMARY_CHARS,
    _advisory_review_view,
)
from virtuoso.storage.task_store import TaskNotFoundError  # noqa: E402
from virtuoso.ui.desktop.api_client import (  # noqa: E402
    ADVISORY_REVIEW_TIMEOUT_SECONDS,
    DesktopApiClient,
)
from virtuoso.ui.desktop.dialogs import (  # noqa: E402
    ADVISORY_BLOCKED_TEXT,
    AdvisoryReviewDialog,
    advisory_review_text,
)
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow  # noqa: E402
from web_legacy_fixture import legacy_create_app as create_app  # noqa: E402

SECRET = "ghp_" + "B" * 36


def task(review="pending", snapshot="a" * 40, suggestions=()):
    return {
        "review": {"status": review} if review else None,
        "workspace": {"snapshot_commit": snapshot},
        "advisory_reviews": list(suggestions),
    }


def suggestion(index=0, findings=1, summary="ok"):
    return {
        "suggestion_id": f"s{index}",
        "reviewer": "claude-reviewer",
        "verdict": "needs_changes",
        "confidence": 0.8,
        "effective_status": "generated",
        "fresh": True,
        "snapshot_commit": "b" * 40,
        "summary": summary,
        "failure_reason": None,
        "findings": [
            {"severity": "high", "file": "a.py", "line_start": "x" if i else 3,
             "title": "t", "message": f"m {SECRET}"}
            for i in range(findings)
        ],
    }


class AdvisoryViewTests(unittest.TestCase):
    def test_gate_follows_permission_review_snapshot_and_reviewers(self):
        names = ("claude-reviewer",)
        cases = [
            (task(), False, names, "permission_denied"),
            (task(review="accepted"), True, names, "review_not_pending"),
            (task(review=None), True, names, "review_not_pending"),
            (task(snapshot=None), True, names, "snapshot_required"),
            (task(), True, (), "no_reviewers"),
            (task(), True, names, None),
        ]
        for payload, can_run, reviewers, blocked in cases:
            view = _advisory_review_view(payload, can_run=can_run, reviewer_names=reviewers)
            self.assertEqual(view["blocked_reason"], blocked, (payload, can_run, reviewers))
            self.assertEqual(view["can_run"], blocked is None)
            self.assertEqual(view["reviewers"], list(reviewers) if can_run else [])

    def test_records_are_redacted_and_bounded(self):
        records = [suggestion(i) for i in range(ADVISORY_VIEW_MAX_SUGGESTIONS + 2)]
        records[-1] = suggestion(
            99, findings=ADVISORY_VIEW_MAX_FINDINGS + 3,
            summary=f"{SECRET} " + "s" * (ADVISORY_VIEW_SUMMARY_CHARS * 2),
        )
        view = _advisory_review_view(task(suggestions=records), can_run=True, reviewer_names=("r",))
        self.assertEqual(view["suggestion_count"], ADVISORY_VIEW_MAX_SUGGESTIONS + 2)
        self.assertEqual(len(view["suggestions"]), ADVISORY_VIEW_MAX_SUGGESTIONS)
        self.assertEqual(view["suggestions"][0]["suggestion_id"], "s2")
        last = view["suggestions"][-1]
        self.assertEqual(last["finding_count"], ADVISORY_VIEW_MAX_FINDINGS + 3)
        self.assertEqual(len(last["findings"]), ADVISORY_VIEW_MAX_FINDINGS)
        self.assertEqual(last["findings"][0]["line_start"], 3)
        self.assertIsNone(last["findings"][1]["line_start"])
        self.assertEqual(len(last["summary"]), ADVISORY_VIEW_SUMMARY_CHARS)
        self.assertEqual(last["snapshot_commit"], "b" * 12)
        self.assertNotIn(SECRET, json.dumps(view))

    def test_endpoint_maps_errors(self):
        service = MagicMock(spec=CoordinationService)
        service.authorization = MagicMock()
        app =create_app(settings=Settings.from_environment(), service=service)
        endpoint = next(
            route.endpoint for route in app.routes
            if getattr(route, "path", "") == "/tasks/{project}/{task_id}/advisory-reviews.json"
        )
        for error, status in (
            (AuthorizationDenied("no"), 403),
            (TaskNotFoundError("task_x"), 404),
            (ValueError("bad"), 400),
        ):
            service.get_task.side_effect = error
            with self.assertRaises(HTTPException) as raised:
                endpoint("demo", "task_x")
            self.assertEqual(raised.exception.status_code, status)


class AdvisoryClientTests(unittest.TestCase):
    def setUp(self):
        self.client = DesktopApiClient("http://127.0.0.1:8000")
        self.client.request = MagicMock(return_value={})

    def test_get_and_run_send_the_web_form_fields(self):
        self.client.get_advisory_reviews("demo", "task_1")
        self.client.request.assert_called_with("GET", "/tasks/demo/task_1/advisory-reviews.json")
        self.client.run_advisory_review("demo", "task_1", " claude-reviewer ", [" a ", "", "b"])
        self.client.request.assert_called_with(
            "POST", "/tasks/demo/task_1/advisory-reviews",
            data={"excluded_reviewers": "a,b", "reviewer_name": "claude-reviewer"},
            timeout=ADVISORY_REVIEW_TIMEOUT_SECONDS,
        )
        self.client.run_advisory_review("demo", "task_1")
        self.client.request.assert_called_with(
            "POST", "/tasks/demo/task_1/advisory-reviews",
            data={"excluded_reviewers": ""}, timeout=ADVISORY_REVIEW_TIMEOUT_SECONDS,
        )


class AdvisoryDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def dialog(self, view):
        dialog = AdvisoryReviewDialog("task_1", view)
        self.addCleanup(dispose_widget, dialog)
        return dialog

    def test_runnable_dialog_returns_selection(self):
        view = _advisory_review_view(
            task(suggestions=[suggestion()]), can_run=True, reviewer_names=("claude-reviewer",)
        )
        dialog = self.dialog(view)
        self.assertTrue(dialog.run_btn.isEnabled())
        self.assertFalse(dialog.blocked_label.isVisibleTo(dialog))
        self.assertIn("needs_changes", dialog.evidence.toPlainText())
        self.assertIsNone(dialog.selected_reviewer())
        dialog.reviewer_combo.setCurrentIndex(1)
        dialog.excluded_edit.setText(" x , ,y")
        self.assertEqual(dialog.selected_reviewer(), "claude-reviewer")
        self.assertEqual(dialog.excluded_reviewers(), ["x", "y"])
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.Accepted)

    def test_blocked_dialog_explains_and_refuses(self):
        dialog = self.dialog({"can_run": False, "blocked_reason": "snapshot_required"})
        self.assertFalse(dialog.run_btn.isEnabled())
        self.assertFalse(dialog.reviewer_combo.isEnabled())
        self.assertEqual(dialog.blocked_label.textFormat(), Qt.PlainText)
        self.assertEqual(dialog.blocked_label.text(), ADVISORY_BLOCKED_TEXT["snapshot_required"])
        self.assertTrue(dialog.blocked_label.isVisibleTo(dialog))
        dialog.accept()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertIn("kaydı yok", dialog.evidence.toPlainText())

    def test_text_lists_hidden_findings_and_records(self):
        item = {"reviewer": "r", "verdict": "v", "fresh": False, "effective_status": "stale",
                "failure_reason": "boom", "finding_count": 3,
                "findings": [{"severity": "low", "file": "f", "line_start": None,
                              "title": "t", "message": "m"}, "junk"]}
        text = advisory_review_text({"suggestions": [item, "junk"], "suggestion_count": 5})
        self.assertIn("stale", text)
        self.assertIn("boom", text)
        self.assertIn("f:-", text)
        self.assertIn("+1 bulgu", text)
        self.assertIn("toplam 5", text)


class AdvisoryMainWindowTests(unittest.TestCase):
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

    def drain(self):
        for _ in range(3):
            self.window.thread_pool.waitForDone(5000)
            self.app.processEvents()

    def test_action_needs_advisory_records_and_selection(self):
        window = self.window
        window._apply_advisory_review_action({}, "proj1", "task_1")
        self.assertFalse(window.act_advisory_review.isEnabled())
        window._apply_advisory_review_action({"advisory_reviews": []}, "proj1", "task_1")
        self.assertTrue(window.act_advisory_review.isEnabled())
        window.selected_task_id = "task_other"
        window._open_advisory_review()
        self.drain()
        self.client.get_advisory_reviews.assert_not_called()

    @patch("virtuoso.ui.desktop.main_window.QMessageBox")
    @patch("virtuoso.ui.desktop.main_window.AdvisoryReviewDialog")
    def test_open_run_and_show_result(self, mock_dialog, mock_box):
        window = self.window
        window._apply_advisory_review_action({"advisory_reviews": []}, "proj1", "task_1")
        view = {"can_run": True, "reviewers": ["claude-reviewer"]}
        self.client.get_advisory_reviews.return_value = view
        self.client.run_advisory_review.return_value = {
            "status": "generated", "verdict": "needs_changes",
            "summary": f"Token {SECRET}", "findings": [{}],
        }
        mock_dialog.return_value.exec.return_value = QDialog.Accepted
        mock_dialog.return_value.selected_reviewer.return_value = "claude-reviewer"
        mock_dialog.return_value.excluded_reviewers.return_value = ["x"]
        window.refresh_all = MagicMock()
        window.act_advisory_review.trigger()
        self.drain()
        self.client.get_advisory_reviews.assert_called_once_with("proj1", "task_1")
        self.assertEqual(mock_dialog.call_args[0][:2], ("task_1", view))
        self.client.run_advisory_review.assert_called_once_with(
            "proj1", "task_1", "claude-reviewer", ["x"])
        box = mock_box.return_value
        box.setTextFormat.assert_called_with(Qt.PlainText)
        shown = box.setText.call_args[0][0]
        self.assertIn("needs_changes", shown)
        self.assertNotIn(SECRET, shown)
        window.refresh_all.assert_called_once()

    @patch("virtuoso.ui.desktop.main_window.AdvisoryReviewDialog")
    def test_cancelled_dialog_runs_nothing(self, mock_dialog):
        window = self.window
        window._apply_advisory_review_action({"advisory_reviews": []}, "proj1", "task_1")
        self.client.get_advisory_reviews.return_value = {"can_run": True}
        mock_dialog.return_value.exec.return_value = QDialog.Rejected
        window.act_advisory_review.trigger()
        self.drain()
        mock_dialog.return_value.deleteLater.assert_called_once()
        self.client.run_advisory_review.assert_not_called()

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    def test_errors_are_redacted(self, mock_critical):
        window = self.window
        window._apply_advisory_review_action({"advisory_reviews": []}, "proj1", "task_1")
        self.client.get_advisory_reviews.side_effect = RuntimeError(f"denied {SECRET}")
        window.act_advisory_review.trigger()
        self.drain()
        message = mock_critical.call_args[0][2]
        self.assertIn("denied", message)
        self.assertNotIn(SECRET, message)


if __name__ == "__main__":
    unittest.main()
