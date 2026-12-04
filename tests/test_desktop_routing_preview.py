"""Desktop read-only routing previews (#88).

Agent routing preview in the create-task dialog and advisory reviewer
preview in the advisory dialog. The daemon is a mock; payloads are built
from the real decision dataclasses so key names cannot drift.
"""

import os
import sys
import unittest
from unittest.mock import MagicMock

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import env_guards  # noqa: E402
from qt_cleanup import dispose_widget  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from virtuoso.core.reviewer_routing import (  # noqa: E402
    ReviewerCandidateScore,
    ReviewerSelectionDecision,
)
from virtuoso.core.routing import RoutingCandidate, RoutingDecision  # noqa: E402
from virtuoso.ui.desktop.api_client import ApiError, DesktopApiClient  # noqa: E402
from virtuoso.ui.desktop.dialogs import (  # noqa: E402
    ADVISORY_BLOCKED_TEXT,
    REVIEWER_PREVIEW_EMPTY,
    REVIEWER_PREVIEW_PENDING,
    REVIEWER_PREVIEW_STALE,
    ROUTING_PREVIEW_EMPTY,
    ROUTING_PREVIEW_MAX_CANDIDATES,
    ROUTING_PREVIEW_NEEDS_PROJECT,
    ROUTING_PREVIEW_REASON_CHARS,
    ROUTING_PREVIEW_STALE,
    AdvisoryReviewDialog,
    CreateTaskDialog,
    preview_error_text,
    reviewer_preview_text,
    routing_preview_text,
)
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow  # noqa: E402

SECRET = "ghp_" + "C" * 36


def agent_candidate(agent="codex", eligible=True, reason="matched code.modify"):
    return RoutingCandidate(
        agent=agent, eligible=eligible, available=True, matched_required=("code.modify",),
        missing_required=(), matched_preferred=(), preferred_agent=False, matched_roles=(),
        priority=1, score=10, reason=reason,
    )


def routing_preview(selected="codex", candidates=None, reason="highest score"):
    decision = RoutingDecision(
        schema_version=1, routing_id="r1", task_id="preview", project="proj1", attempt=0,
        selected_agent=selected, mode="automatic", required_capabilities=("code.modify",),
        preferred_capabilities=(), excluded_agents=(), preferred_agents=(), preferred_roles=(),
        requirement_resolution_id=None, matched_capabilities=("code.modify",),
        candidate_scores=tuple(candidates if candidates is not None else [agent_candidate()]),
        reason=reason, created_at="2026-12-04T00:00:00Z",
    )
    return {"requirements": {}, "routing": decision.to_dict(), "persisted": False}


def reviewer_preview(selected="claude-reviewer", reason="separated reviewer"):
    score = ReviewerCandidateScore(
        reviewer="claude-reviewer", agent_key="claude", eligible=True, enabled=True,
        available=True, has_review_capability=True, separated=True, preferred=False,
        priority=1, score=5, reason="separated from implementer",
    )
    decision = ReviewerSelectionDecision(
        schema_version=1, selection_id="s1", task_id="task_1", project="proj1",
        workspace_id="w1", snapshot_commit="a" * 40, mode="automatic",
        selected_reviewer=selected, implementing_agent="codex", requested_reviewer="auto",
        preferred_reviewers=(), excluded_reviewers=(), candidate_scores=(score,),
        reason=reason, created_at="2026-12-04T00:00:00Z",
    )
    value = decision.to_dict()
    value["persisted"] = False
    return value


class PreviewClientTests(unittest.TestCase):
    def setUp(self):
        self.client = DesktopApiClient("http://127.0.0.1:8000")
        self.client.request = MagicMock(return_value={"ok": 1})

    def test_agent_preview_is_get_with_quoted_project(self):
        self.client.preview_routing("a/b", agent="", required_capabilities="code.modify",
                                    preferred_capabilities="x", excluded_agents="gemini")
        self.client.request.assert_called_once_with(
            "GET", "/routing/a%2Fb/preview",
            params={"agent": "auto", "required_capabilities": "code.modify",
                    "preferred_capabilities": "x", "excluded_agents": "gemini"},
        )

    def test_reviewer_preview_defaults_to_auto(self):
        self.client.preview_reviewer_routing("p", "t/1", "  ")
        self.client.request.assert_called_once_with(
            "GET", "/reviewer-routing/p/t%2F1/preview", params={"requested_reviewer": "auto"})
        self.client.request.reset_mock()
        self.client.preview_reviewer_routing("p", "t", " claude-reviewer ")
        self.assertEqual(self.client.request.call_args.kwargs["params"],
                         {"requested_reviewer": "claude-reviewer"})


class PreviewTextTests(unittest.TestCase):
    def test_agent_text_names_selection_reason_and_candidates(self):
        text = routing_preview_text(routing_preview())
        self.assertIn("Seçilecek ajan: codex", text)
        self.assertIn("Mod: automatic", text)
        self.assertIn("highest score", text)
        self.assertIn("- codex · uygun · puan 10 · matched code.modify", text)
        self.assertIn("kaydedilmez", text)

    def test_agent_text_redacts_bounds_and_caps_candidates(self):
        many = [agent_candidate(f"a{i}", eligible=False, reason="x" * 1000)
                for i in range(ROUTING_PREVIEW_MAX_CANDIDATES + 2)]
        text = routing_preview_text(routing_preview(None, many, reason=f"token {SECRET}"))
        self.assertIn("yok (uygun ajan bulunamadı)", text)
        self.assertNotIn(SECRET, text)
        self.assertIn("uygun değil", text)
        self.assertIn("(+2 aday gösterilmiyor)", text)
        self.assertNotIn("x" * ROUTING_PREVIEW_REASON_CHARS, text)
        self.assertNotIn("- a11 ", text)

    def test_agent_text_survives_junk(self):
        text = routing_preview_text({"routing": "junk"})
        self.assertIn("Seçilecek ajan: yok", text)
        self.assertIn("Mod: -", text)
        self.assertNotIn("Adaylar", text)
        self.assertNotIn("Adaylar", routing_preview_text({"routing": {"candidate_scores": ["x"]}}))

    def test_reviewer_text_and_exclusion_note(self):
        text = reviewer_preview_text(reviewer_preview())
        self.assertIn("Seçilecek reviewer: claude-reviewer", text)
        self.assertIn("uygulayan ajan: codex", text)
        self.assertIn("- claude-reviewer · uygun · puan 5", text)
        self.assertIn("Hariç tut", text)
        empty = reviewer_preview_text(reviewer_preview(None, reason=SECRET))
        self.assertIn("yok (uygun reviewer bulunamadı)", empty)
        self.assertNotIn(SECRET, empty)

    def test_error_text_prefers_api_detail_and_redacts(self):
        self.assertIn("Unknown project", preview_error_text(ApiError(400, "Unknown project: x")))
        shown = preview_error_text(RuntimeError(f"boom {SECRET}\n" + "y" * 2000))
        self.assertTrue(shown.startswith("Önizleme alınamadı: boom"))
        self.assertNotIn(SECRET, shown)
        self.assertLess(len(shown), 600)


class CreateTaskPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def dialog(self, **kwargs):
        self.client = MagicMock(spec=DesktopApiClient)
        dialog = CreateTaskDialog(api_client=self.client, projects=["p"], **kwargs)
        self.addCleanup(dispose_widget, dialog)
        return dialog

    def test_preview_sends_current_inputs_and_shows_plain_text(self):
        dialog = self.dialog(default_project="p")
        self.assertEqual(dialog.routing_preview.toPlainText(), ROUTING_PREVIEW_EMPTY)
        self.assertTrue(dialog.routing_preview.isReadOnly())
        dialog.agent_combo.setCurrentIndex(0)
        dialog.read_only_check.setChecked(True)
        dialog.pref_caps_input.setText(" fast ")
        key = next(iter(dialog.excluded_checks))
        dialog.excluded_checks[key].setChecked(True)
        self.client.preview_routing.return_value = routing_preview()
        dialog.preview_btn.click()
        kwargs = self.client.preview_routing.call_args.kwargs
        self.assertEqual(self.client.preview_routing.call_args.args, ("p",))
        self.assertEqual(kwargs["agent"], "auto")
        self.assertEqual(kwargs["required_capabilities"], dialog.selected_required_capabilities())
        self.assertEqual(kwargs["preferred_capabilities"], "fast")
        self.assertEqual(kwargs["excluded_agents"], key)
        self.assertIn("Seçilecek ajan: codex", dialog.routing_preview.toPlainText())
        self.client.submit_task.assert_not_called()

    def test_changed_inputs_mark_preview_stale(self):
        dialog = self.dialog(default_project="p")
        self.client.preview_routing.return_value = routing_preview()
        dialog.preview_routing()
        dialog.pref_caps_input.setText("changed")
        self.assertEqual(dialog.routing_preview.toPlainText(), ROUTING_PREVIEW_STALE)
        dialog.agent_combo.setCurrentIndex(1)
        self.assertEqual(dialog.routing_preview.toPlainText(), ROUTING_PREVIEW_STALE)

    def test_new_project_is_not_previewed(self):
        dialog = self.dialog()
        self.assertIsNone(dialog.selected_project())
        dialog.preview_routing()
        self.client.preview_routing.assert_not_called()
        self.assertEqual(dialog.routing_preview.toPlainText(), ROUTING_PREVIEW_NEEDS_PROJECT)
        dialog.pref_caps_input.setText("x")
        self.assertEqual(dialog.routing_preview.toPlainText(), ROUTING_PREVIEW_NEEDS_PROJECT)

    def test_typed_project_and_redacted_error(self):
        dialog = self.dialog()
        dialog.project_combo.setEditText("📁 typed")
        self.assertEqual(dialog.selected_project(), "typed")
        self.client.preview_routing.side_effect = ApiError(400, f"Unknown project {SECRET}")
        dialog.preview_routing()
        shown = dialog.routing_preview.toPlainText()
        self.assertIn("Önizleme alınamadı: Unknown project", shown)
        self.assertNotIn(SECRET, shown)
        self.client.preview_routing.side_effect = None
        self.client.preview_routing.return_value = ["junk"]
        dialog.preview_routing()
        self.assertIn("Seçilecek ajan: yok", dialog.routing_preview.toPlainText())


class AdvisoryPreviewDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def dialog(self, view):
        dialog = AdvisoryReviewDialog("task_1", view)
        self.addCleanup(dispose_widget, dialog)
        return dialog

    def test_preview_request_answer_and_stale(self):
        dialog = self.dialog({"can_run": True, "reviewers": ["claude-reviewer"]})
        self.assertTrue(dialog.preview_btn.isEnabled())
        self.assertEqual(dialog.preview_output.toPlainText(), REVIEWER_PREVIEW_EMPTY)
        dialog.reviewer_combo.setCurrentIndex(1)
        self.assertEqual(dialog.preview_output.toPlainText(), REVIEWER_PREVIEW_EMPTY)
        asked = []
        dialog.preview_requested.connect(asked.append)
        dialog.preview_btn.click()
        self.assertEqual(asked, ["claude-reviewer"])
        self.assertFalse(dialog.preview_btn.isEnabled())
        self.assertEqual(dialog.preview_output.toPlainText(), REVIEWER_PREVIEW_PENDING)
        dialog.set_preview(reviewer_preview())
        self.assertTrue(dialog.preview_btn.isEnabled())
        self.assertIn("Seçilecek reviewer: claude-reviewer", dialog.preview_output.toPlainText())
        dialog.reviewer_combo.setCurrentIndex(0)
        self.assertEqual(dialog.preview_output.toPlainText(), REVIEWER_PREVIEW_STALE)
        dialog.preview_btn.click()
        self.assertEqual(asked[-1], "auto")
        dialog.set_preview_error(f"409 {SECRET}")
        self.assertNotIn(SECRET, dialog.preview_output.toPlainText())
        self.assertTrue(dialog.preview_btn.isEnabled())

    def test_preview_needs_snapshot_but_not_run_permission(self):
        dialog = self.dialog({"can_run": False, "blocked_reason": "snapshot_required"})
        self.assertFalse(dialog.preview_btn.isEnabled())
        self.assertEqual(dialog.preview_output.toPlainText(), ADVISORY_BLOCKED_TEXT["snapshot_required"])
        allowed = self.dialog({"can_run": False, "blocked_reason": "permission_denied"})
        self.assertTrue(allowed.preview_btn.isEnabled())


class AdvisoryPreviewMainWindowTests(unittest.TestCase):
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

    def test_preview_runs_in_worker_and_answers_open_dialog(self):
        window = self.window
        seen = {}

        def run_dialog(dialog):
            seen["dialog"] = dialog
            self.client.preview_reviewer_routing.return_value = reviewer_preview()
            dialog.preview_btn.click()
            self.drain()
            seen["ok"] = dialog.preview_output.toPlainText()
            self.client.preview_reviewer_routing.side_effect = RuntimeError(f"409 {SECRET}")
            dialog.preview_btn.click()
            self.drain()
            seen["error"] = dialog.preview_output.toPlainText()
            return QDialog.Rejected

        original_exec = AdvisoryReviewDialog.exec
        AdvisoryReviewDialog.exec = run_dialog  # type: ignore[method-assign]
        self.addCleanup(setattr, AdvisoryReviewDialog, "exec", original_exec)
        window._apply_advisory_review_action({"advisory_reviews": []}, "proj1", "task_1")
        window._on_advisory_view(("proj1", "task_1"), {"can_run": True, "reviewers": ["r"]})
        self.client.preview_reviewer_routing.assert_called_with("proj1", "task_1", "auto")
        self.assertIn("Seçilecek reviewer: claude-reviewer", seen["ok"])
        self.assertIn("Önizleme alınamadı", seen["error"])
        self.assertNotIn(SECRET, seen["error"])
        self.assertIsNone(window._advisory_dialog)
        self.client.run_advisory_review.assert_not_called()

    def test_late_answer_after_close_is_dropped(self):
        dialog = MagicMock()
        self.window._advisory_dialog = None
        self.window._on_reviewer_preview(dialog, {"x": 1}, None)
        dialog.set_preview.assert_not_called()
        self.window._advisory_dialog = dialog
        self.window._is_closing = True
        self.window._on_reviewer_preview(dialog, None, "err")
        dialog.set_preview_error.assert_not_called()
        self.window._is_closing = False


if __name__ == "__main__":
    unittest.main()
