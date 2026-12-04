"""Headless UI tests for Virtuoso Desktop PySide6 components."""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

# Force offscreen Qt platform plugin before PySide6 loads
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import env_guards  # noqa: E402
from qt_cleanup import dispose_widget  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog

from virtuoso.ui.desktop.api_client import ApiError, DesktopApiClient
from virtuoso.ui.desktop.dialogs import (
    ACCEPT_REASON_MAX_CHARS,
    ARTIFACT_REASON_MAX_CHARS,
    CONTINUATION_INSTRUCTION_MAX_CHARS,
    ContinuationDialog,
    DELEGATION_REASON_MAX_CHARS,
    ArtifactDecisionDialog,
    artifact_accept_block,
    artifact_content_text,
    PLAN_REJECT_REASON_MAX_CHARS,
    AcceptDialog,
    DelegationDecisionDialog,
    PlanRejectDialog,
    PublishDialog,
    ReworkDialog,
)
from virtuoso.ui.desktop.main_window import (
    BOX_EVIDENCE_NONE,
    READ_ONLY_REPORT_DISPLAY_MAX_CHARS,
    READ_ONLY_REPORT_EMPTY,
    READ_ONLY_REPORT_MISSING,
    VirtuosoMainWindow,
    box_evidence_display,
    delegation_lines,
    continuation_choices,
    pending_delegation_choices,
    delegation_editable_fields,
    specialists_with_undecided_artifacts,
    read_only_report_display,
)
from virtuoso.ui.desktop.reviews_view import workspace_action_state
from virtuoso.ui.desktop.settings_view import (
    POLICY_UNKNOWN,
    connection_target,
    policy_display,
)


class TestDesktopUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance()
        if cls.app is None:
            cls.app = QApplication(sys.argv[:1])

    def setUp(self):
        self.mock_client = MagicMock(spec=DesktopApiClient)
        self.mock_client.is_uds = False
        self.mock_client.base_url = "http://127.0.0.1:8000"
        self.mock_client.socket_path = None

        self.mock_client.health.return_value = {"status": "ok", "service": "virtuoso-daemon"}
        self.mock_client.list_projects.return_value = ["inventory-proj"]
        self.mock_client.list_tasks.return_value = [
            {
                "state": {
                    "id": "task_1",
                    "project": "inventory-proj",
                    "status": "review_pending",
                    "agent": "codex",
                    "attempt": 1,
                    "created_at": "2026-11-04T12:00:00Z",
                    "goal_id": "goal_1",
                    "plan_id": "plan_1",
                    "plan_version_id": "v1",
                }
            },
            {
                "state": {
                    "id": "task_2",
                    "project": "inventory-proj",
                    "status": "completed",
                    "agent": "claude",
                    "attempt": 1,
                    "created_at": "2026-11-04T12:05:00Z",
                }
            },
        ]
        self.mock_client.get_task.return_value = {
            "state": {
                "id": "task_1",
                "project": "inventory-proj",
                "status": "review_pending",
                "agent": "codex",
                "attempt": 1,
                "created_at": "2026-11-04T12:00:00Z",
                "goal_id": "goal_1",
                "plan_id": "plan_1",
                "plan_version_id": "v1",
            }
        }
        self.mock_client.get_task_logs.return_value = {
            "task_id": "task_1",
            "project": "inventory-proj",
            "content": "=== Attempt 1 ===\nValidation PASSED\nTests completed successfully.",
            "returned_lines": 3,
        }

    def tearDown(self):
        self.app.processEvents()

    def test_main_window_initialization_and_tree(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            # Directly trigger success handler to avoid threading delays in unit test
            window._handle_fetch_success(
                (
                    {"status": "ok"},
                    ["inventory-proj"],
                    self.mock_client.list_tasks.return_value,
                ),
                silent=True,
            )

            self.assertEqual(window.tree_widget.topLevelItemCount(), 1)
            proj_item = window.tree_widget.topLevelItem(0)
            self.assertIn("inventory-proj", proj_item.text(0))
            self.assertEqual(proj_item.childCount(), 2)

            task1_item = proj_item.child(0)
            self.assertIn("task_1", task1_item.text(0))
            self.assertEqual(task1_item.text(1), "REVIEW_PENDING")
            self.assertEqual(task1_item.text(2), "codex")

            task2_item = proj_item.child(1)
            self.assertIn("task_2", task2_item.text(0))
            self.assertEqual(task2_item.text(1), "COMPLETED")
        finally:
            dispose_widget(window)

    def test_task_selection_and_button_states(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            window._handle_fetch_success(
                (
                    {"status": "ok"},
                    ["inventory-proj"],
                    self.mock_client.list_tasks.return_value,
                ),
                silent=True,
            )

            # 1. Select task_1 (review_pending)
            window._handle_task_detail_loaded((
                self.mock_client.get_task.return_value,
                self.mock_client.get_task_logs.return_value,
            ))

            self.assertEqual(window.lbl_task_id.text(), "task_1")
            self.assertTrue(window.btn_accept.isEnabled())
            self.assertTrue(window.btn_rework.isEnabled())
            self.assertTrue(window.btn_reject.isEnabled())
            self.assertTrue(window.btn_approve_plan.isEnabled())
            self.assertIn("Validation PASSED", window.log_text_edit.toPlainText())

            # 2. Select task_2 (completed)
            completed_detail = {
                "state": {
                    "id": "task_2",
                    "project": "inventory-proj",
                    "status": "completed",
                    "agent": "claude",
                }
            }
            window._handle_task_detail_loaded((
                completed_detail,
                {"content": "Completed logs", "returned_lines": 1},
            ))

            self.assertEqual(window.lbl_task_id.text(), "task_2")
            # Review buttons MUST be disabled for completed tasks
            self.assertFalse(window.btn_accept.isEnabled())
            self.assertFalse(window.btn_rework.isEnabled())
            self.assertFalse(window.btn_reject.isEnabled())
            self.assertFalse(window.btn_approve_plan.isEnabled())
        finally:
            dispose_widget(window)

    @staticmethod
    def _plan_detail():
        return {"state": {
            "id": "task_plan", "project": "inventory-proj", "status": "review_pending",
            "goal_id": "goal_1", "plan_id": "plan_1", "plan_version_id": "v1",
        }}

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.information")
    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    @patch("virtuoso.ui.desktop.main_window.QMessageBox.warning")
    @patch("virtuoso.ui.desktop.main_window.QMessageBox.question")
    def test_plan_approval_never_acknowledges_high_impact_unasked(
        self, mock_question, mock_warning, mock_critical, mock_info
    ):
        from PySide6.QtWidgets import QMessageBox

        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            window.current_task_detail = self._plan_detail()
            with patch.object(window, "refresh_all"):
                # Declined confirmation sends nothing.
                mock_question.return_value = QMessageBox.No
                window._approve_plan()
                self._drain_workers(window)
                self.mock_client.approve_plan.assert_not_called()

                # Plain approval: no acknowledgement is sent.
                mock_question.return_value = QMessageBox.Yes
                self.mock_client.approve_plan.return_value = {"decision": {}}
                window._approve_plan()
                self._drain_workers(window)
                self.mock_client.approve_plan.assert_called_once_with(
                    "inventory-proj", "goal_1", "plan_1", high_impact_acknowledged=False
                )
                mock_warning.assert_not_called()

                # Accepted nodes change: the daemon refuses; a second, explicit
                # question decides; "No" sends nothing more.
                self.mock_client.approve_plan.reset_mock()
                self.mock_client.approve_plan.side_effect = ApiError(
                    409, "accepted_node_change_acknowledgement_required"
                )
                mock_warning.return_value = QMessageBox.No
                window._approve_plan()
                self._drain_workers(window)
                self.assertEqual(self.mock_client.approve_plan.call_count, 1)
                mock_warning.assert_called_once()
                mock_critical.assert_not_called()

                # "Yes" resends with the acknowledgement, exactly once.
                self.mock_client.approve_plan.reset_mock()
                self.mock_client.approve_plan.side_effect = [
                    ApiError(409, "accepted_node_change_acknowledgement_required"),
                    {"decision": {}},
                ]
                mock_warning.reset_mock()
                mock_warning.return_value = QMessageBox.Yes
                window._approve_plan()
                self._drain_workers(window)
                self.assertEqual(
                    [c.kwargs["high_impact_acknowledged"] for c in self.mock_client.approve_plan.call_args_list],
                    [False, True],
                )
                mock_warning.assert_called_once()
                mock_critical.assert_not_called()

                # Any other refusal is shown redacted, without a second question.
                secret = "ghp_" + "C" * 36
                self.mock_client.approve_plan.reset_mock()
                self.mock_client.approve_plan.side_effect = ApiError(409, f"replan_request_stale {secret}")
                mock_warning.reset_mock()
                window._approve_plan()
                self._drain_workers(window)
                mock_warning.assert_not_called()
                mock_critical.assert_called_once()
                self.assertNotIn(secret, mock_critical.call_args[0][2])
        finally:
            self._drain_workers(window)
            dispose_widget(window)
            self.app.processEvents()

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_plan_reject_dialog_requires_bounded_reason(self, mock_warning):
        dialog = PlanRejectDialog("plan_1", "goal_1")
        try:
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), 0)
            dialog.reason_text.setPlainText("x" * (PLAN_REJECT_REASON_MAX_CHARS + 1))
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), 0)
            self.assertEqual(mock_warning.call_count, 2)
            dialog.reason_text.setPlainText("  Hedefle uyumsuz  ")
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), QDialog.Accepted)
            self.assertEqual(dialog.get_reason(), "Hedefle uyumsuz")
        finally:
            dispose_widget(dialog)

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.information")
    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    @patch("virtuoso.ui.desktop.main_window.PlanRejectDialog")
    def test_plan_rejection_sends_reason_only_after_dialog(self, mock_dialog, mock_critical, mock_info):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            self.assertFalse(window.btn_reject_plan.isEnabled())
            self.assertIn(window.btn_reject_plan, window.task_more_menu.actions())
            detail = self._plan_detail()
            window._handle_task_detail_loaded(
                (detail, {"content": ""}, "inventory-proj", "task_plan", window._task_request_id, "")
            )
            self.assertTrue(window.btn_reject_plan.isEnabled())

            with patch.object(window, "refresh_all"):
                mock_dialog.return_value.exec.return_value = QDialog.Rejected
                window.btn_reject_plan.trigger()
                self._drain_workers(window)
                self.mock_client.reject_plan.assert_not_called()

                mock_dialog.return_value.exec.return_value = QDialog.Accepted
                mock_dialog.return_value.get_reason.return_value = "Kapsam yanlış"
                window.btn_reject_plan.trigger()
                self._drain_workers(window)
                mock_dialog.assert_called_with("plan_1", "goal_1", window)
                self.mock_client.reject_plan.assert_called_once_with(
                    "inventory-proj", "goal_1", "plan_1", "Kapsam yanlış"
                )
                mock_critical.assert_not_called()

                secret = "ghp_" + "D" * 36
                self.mock_client.reject_plan.side_effect = ApiError(409, f"Plan already decided {secret}")
                window.btn_reject_plan.trigger()
                self._drain_workers(window)
                mock_critical.assert_called_once()
                self.assertNotIn(secret, mock_critical.call_args[0][2])

            # A task without a plan offers no rejection.
            window._handle_task_detail_loaded((
                {"state": {"id": "task_x", "project": "inventory-proj", "status": "running"}},
                {"content": ""}, "inventory-proj", "task_x", window._task_request_id, "",
            ))
            self.assertFalse(window.btn_reject_plan.isEnabled())

            # The Workflows view offers the same action when a plan can be approved.
            window.workflows_view.set_plan_actions_enabled(True, False)
            self.assertTrue(window.workflows_view.act_reject_plan.isEnabled())
            window.workflows_view.set_plan_actions_enabled(False, False)
            self.assertFalse(window.workflows_view.act_reject_plan.isEnabled())
            # Its signal reaches the same flow (dialog opened for the loaded plan).
            window._handle_task_detail_loaded(
                (detail, {"content": ""}, "inventory-proj", "task_plan", window._task_request_id, "")
            )
            mock_dialog.reset_mock()
            mock_dialog.return_value.exec.return_value = QDialog.Rejected
            window.workflows_view.reject_plan_requested.emit()
            mock_dialog.assert_called_once_with("plan_1", "goal_1", window)
        finally:
            self._drain_workers(window)
            dispose_widget(window)
            self.app.processEvents()

    _DELEGATION_SUMMARY = {
        "delegations": [
            {"delegation_id": "d1", "derived_status": "proposed", "title": "<b>Araştırma</b>",
             "proposed_by_agent": "codex", "expected_artifact_types": ["research_summary"],
             "decision": None, "specialist_task": None, "artifacts": []},
            {"delegation_id": "d2", "derived_status": "awaiting_artifact", "title": "",
             "proposed_by_agent": "codex", "expected_artifact_types": [],
             "decision": {"decision": "approved", "reason": "uygun"},
             "specialist_task": {"id": "task_s", "agent": "claude-code", "status": "succeeded"},
             "artifacts": [{"artifact_id": "a1", "fresh": True}, {"artifact_id": "a2", "fresh": False}]},
        ],
        "issue_count": 2,
    }

    def test_delegation_lines_are_plain_and_complete(self):
        self.assertEqual(delegation_lines(None), [])
        self.assertEqual(delegation_lines({"delegations": ["x"]}), [])
        lines = delegation_lines(self._DELEGATION_SUMMARY)
        self.assertEqual(lines[0], "● <b>Araştırma</b> — Onay bekliyor · öneren: codex")
        self.assertEqual(lines[1], "   Beklenen artifact: research_summary")
        self.assertEqual(lines[2], "● d2 — İnceleme bekliyor · öneren: codex")
        self.assertEqual(lines[3], "   Beklenen artifact: yok")
        self.assertEqual(lines[4], "   Uzman: task_s (claude-code, succeeded) · artifact: 2 (1 güncel)")
        self.assertEqual(lines[5], "   Karar gerekçesi: uygun")
        self.assertIn("2 delegasyon kaydı okunamadı", lines[6])

    def test_drawer_delegation_section_follows_proposal_count(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            base = {"id": "task_p", "project": "inventory-proj", "status": "review_pending"}

            def load(detail, delegations=(None, None)):
                window._handle_task_detail_loaded(
                    (detail, {"content": ""}, "inventory-proj", detail["id"], window._task_request_id, "", delegations)
                )

            load({**base, "delegation_proposal_count": 2}, (self._DELEGATION_SUMMARY, None))
            self.assertFalse(window.delegation_section.isHidden())
            self.assertEqual(window.lbl_delegations.textFormat(), Qt.PlainText)
            self.assertIn("<b>Araştırma</b>", window.lbl_delegations.text())
            self.assertIn("/tasks/inventory-proj/task_p/delegations", window.lbl_delegation_note.text())

            load({**base, "delegation_proposal_count": 1}, (None, "API error (403): denied"))
            self.assertIn("ayrıntı alınamadı: API error (403)", window.lbl_delegations.text())

            # No proposals: the section hides and keeps nothing from the previous task.
            load({**base, "id": "task_q", "delegation_proposal_count": 0})
            self.assertTrue(window.delegation_section.isHidden())
            self.assertEqual(window.lbl_delegations.text(), "")
            load({"id": "task_r", "project": "inventory-proj", "status": "queued"})
            self.assertTrue(window.delegation_section.isHidden())
        finally:
            dispose_widget(window)
            self.app.processEvents()

    def test_detail_fetch_asks_for_delegations_only_when_proposed(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            self.mock_client.get_task_logs.return_value = {"content": ""}
            self.mock_client.get_task_delegations.reset_mock()
            self.mock_client.get_task.return_value = {"id": "task_p", "project": "inventory-proj", "delegation_proposal_count": 0}
            window._async_load_task_detail("inventory-proj", "task_p")
            self._drain_workers(window)
            self.mock_client.get_task_delegations.assert_not_called()
            self.mock_client.get_task.return_value = {"id": "task_p", "project": "inventory-proj", "delegation_proposal_count": 1}
            self.mock_client.get_task_delegations.return_value = self._DELEGATION_SUMMARY
            window._async_load_task_detail("inventory-proj", "task_p")
            self._drain_workers(window)
            self.mock_client.get_task_delegations.assert_called_once_with("inventory-proj", "task_p")
            self.assertIn("Onay bekliyor", window.lbl_delegations.text())
        finally:
            self._drain_workers(window)
            dispose_widget(window)
            self.app.processEvents()

    def test_pending_delegation_choices_need_permission_and_proposed_status(self):
        summary = dict(self._DELEGATION_SUMMARY, can_decide=True)
        self.assertEqual(
            pending_delegation_choices(summary),
            [("d1", "<b>Araştırma</b> · öneren: codex")],
        )
        self.assertEqual(pending_delegation_choices(dict(summary, can_decide=False)), [])
        self.assertEqual(pending_delegation_choices(self._DELEGATION_SUMMARY), [])
        self.assertEqual(pending_delegation_choices(None), [])

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_delegation_decision_dialog_rules(self, mock_warning):
        dialog = DelegationDecisionDialog([("d1", "Araştırma"), ("d3", "Sözleşme")])
        try:
            self.assertEqual((dialog.decision(), dialog.selected_delegation_id()), ("approved", "d1"))
            dialog.allow_parent_check.setChecked(True)
            self.assertTrue(dialog.allow_parent_agent())
            # Rejecting clears and locks the parent-agent option and needs a reason.
            dialog.reject_radio.setChecked(True)
            self.assertFalse(dialog.allow_parent_check.isChecked())
            self.assertFalse(dialog.allow_parent_check.isEnabled())
            self.assertFalse(dialog.allow_parent_agent())
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), 0)
            dialog.reason_text.setPlainText("y" * (DELEGATION_REASON_MAX_CHARS + 1))
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), 0)
            self.assertEqual(mock_warning.call_count, 2)
            dialog.proposal_combo.setCurrentIndex(1)
            dialog.reason_text.setPlainText(" kapsam dışı ")
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), QDialog.Accepted)
            self.assertEqual(
                (dialog.decision(), dialog.selected_delegation_id(), dialog.get_reason()),
                ("rejected", "d3", "kapsam dışı"),
            )
        finally:
            dispose_widget(dialog)

    _EDITABLE = {
        "title": "Araştırma", "description": "Kısıtları incele", "reason": "Belirsizlik",
        "required_capabilities": ["research.perform"], "preferred_capabilities": [],
        "preferred_roles": ["researcher"], "expected_artifact_types": ["research_summary"],
        "altered_fields": ["description"],
    }

    def test_delegation_editable_fields_need_permission_and_proposed_status(self):
        delegations = [
            dict(self._DELEGATION_SUMMARY["delegations"][0], editable=self._EDITABLE),
            dict(self._DELEGATION_SUMMARY["delegations"][1], editable=self._EDITABLE),
            {"delegation_id": "d4", "derived_status": "proposed", "editable": "x"},
            "bozuk",
        ]
        summary = {"delegations": delegations, "can_decide": True}
        self.assertEqual(delegation_editable_fields(summary), {"d1": self._EDITABLE})
        self.assertEqual(delegation_editable_fields(dict(summary, can_decide=False)), {})
        self.assertEqual(delegation_editable_fields(None), {})

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_delegation_dialog_modify_sends_only_changed_fields(self, mock_warning):
        dialog = DelegationDecisionDialog(
            [("d1", "Araştırma"), ("d3", "Sözleşme")], editable={"d1": self._EDITABLE, "d9": "x"}
        )
        try:
            # The edit panel shows only for modify, prefilled with the daemon's view.
            self.assertTrue(dialog.modify_radio.isEnabled())
            self.assertTrue(dialog.edit_panel.isHidden())
            dialog.modify_radio.setChecked(True)
            self.assertFalse(dialog.edit_panel.isHidden())
            self.assertEqual(dialog.decision(), "modified")
            self.assertEqual(dialog.edit_title.text(), "Araştırma")
            self.assertEqual(dialog.edit_fields["preferred_roles"].text(), "researcher")
            self.assertIn("Açıklama", dialog.altered_label.text())
            self.assertEqual(dialog.altered_label.textFormat(), Qt.PlainText)

            # Nothing changed: refused, the operator should approve as is.
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), 0)
            dialog.edit_title.setText("  ")
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), 0)
            dialog.edit_reason.setPlainText("r" * 2001)
            dialog.edit_title.setText("Dar kapsam")
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), 0)
            self.assertEqual(mock_warning.call_count, 3)

            dialog.edit_reason.setPlainText(" Belirsizlik ")
            dialog.edit_fields["preferred_roles"].setText("researcher, architect ,")
            dialog.allow_parent_check.setChecked(True)
            self.assertEqual(
                dialog.modified_fields(),
                {"title": "Dar kapsam", "preferred_roles": ["researcher", "architect"]},
            )
            self.assertTrue(dialog.allow_parent_agent())
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), QDialog.Accepted)

            # A proposal without daemon fields cannot be modified; the choice falls back.
            dialog.proposal_combo.setCurrentIndex(1)
            self.assertFalse(dialog.modify_radio.isEnabled())
            self.assertEqual(dialog.decision(), "approved")
            self.assertTrue(dialog.edit_panel.isHidden())
            self.assertEqual(dialog.edit_title.text(), "")
            self.assertTrue(dialog.altered_label.isHidden())
        finally:
            dispose_widget(dialog)

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    @patch("virtuoso.ui.desktop.main_window.DelegationDecisionDialog")
    def test_drawer_delegation_decision_flow(self, mock_dialog, mock_critical):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            detail = {"id": "task_p", "project": "inventory-proj", "status": "running", "delegation_proposal_count": 2}

            def load(summary):
                window._handle_task_detail_loaded(
                    (detail, {"content": ""}, "inventory-proj", "task_p", window._task_request_id, "", (summary, None))
                )

            load(self._DELEGATION_SUMMARY)  # no decide permission
            self.assertTrue(window.btn_delegation_decide.isHidden())
            load(dict(self._DELEGATION_SUMMARY, can_decide=True))
            self.assertFalse(window.btn_delegation_decide.isHidden())

            window.selected_project, window.selected_task_id = "inventory-proj", "task_p"
            self.mock_client.get_task.return_value = detail
            self.mock_client.get_task_logs.return_value = {"content": ""}
            self.mock_client.get_task_delegations.return_value = dict(self._DELEGATION_SUMMARY, can_decide=True)
            dialog = mock_dialog.return_value
            dialog.exec.return_value = QDialog.Rejected
            window.btn_delegation_decide.click()
            self._drain_workers(window)
            self.mock_client.decide_delegation.assert_not_called()

            dialog.exec.return_value = QDialog.Accepted
            dialog.selected_delegation_id.return_value = "d1"
            dialog.decision.return_value = "approved"
            dialog.get_reason.return_value = "uygun"
            dialog.allow_parent_agent.return_value = False
            self.mock_client.get_task.reset_mock()
            window.btn_delegation_decide.click()
            self._drain_workers(window)
            mock_dialog.assert_called_with([("d1", "<b>Araştırma</b> · öneren: codex")], window, editable={})
            self.mock_client.decide_delegation.assert_called_once_with(
                "inventory-proj", "task_p", "d1", "approved", "uygun", allow_parent_agent=False
            )
            self.mock_client.get_task.assert_called_once_with("inventory-proj", "task_p")
            self.assertIn("uzman görev oluşturuldu", window.status_bar.currentMessage())

            # Modify-and-approve passes only the changed fields on to the client.
            self.mock_client.decide_delegation.reset_mock()
            dialog.decision.return_value = "modified"
            dialog.modified_fields.return_value = {"title": "Dar kapsam"}
            window.btn_delegation_decide.click()
            self._drain_workers(window)
            self.mock_client.decide_delegation.assert_called_once_with(
                "inventory-proj", "task_p", "d1", "modified", "uygun",
                allow_parent_agent=False, modified={"title": "Dar kapsam"},
            )
            self.assertIn("değiştirilerek onaylandı", window.status_bar.currentMessage())

            secret = "ghp_" + "F" * 36
            self.mock_client.decide_delegation.side_effect = ApiError(409, f"delegation_already_decided {secret}")
            window.btn_delegation_decide.click()
            self._drain_workers(window)
            mock_critical.assert_called_once()
            self.assertNotIn(secret, mock_critical.call_args[0][2])

            # Another selected task: the loaded choices are not acted on.
            self.mock_client.decide_delegation.reset_mock()
            mock_dialog.reset_mock()
            window.selected_task_id = "task_other"
            window._decide_delegation()
            mock_dialog.assert_not_called()
            self.mock_client.decide_delegation.assert_not_called()
        finally:
            self._drain_workers(window)
            dispose_widget(window)
            self.app.processEvents()

    _ARTIFACTS = [
        {"artifact_id": "a1", "artifact_type": "research_summary", "title": "Bulgular",
         "summary": "Özet metni", "payload": {"question": "Ne?", "findings": ["f1", "f2"], "open_questions": []},
         "derived_status": "validated", "fresh": True, "source_agent": "claude-code", "task_id": "task_s"},
        {"artifact_id": "a2", "artifact_type": "generic_note", "title": "Eski not", "summary": "s",
         "payload": {}, "derived_status": "stale", "fresh": False, "task_id": "task_s"},
        {"artifact_id": "a3", "artifact_type": "generic_note", "title": "Karar verilmiş", "summary": "s",
         "payload": {}, "derived_status": "accepted", "fresh": True, "task_id": "task_s"},
    ]

    def test_artifact_helpers(self):
        self.assertIsNone(artifact_accept_block(self._ARTIFACTS[0]))
        self.assertIn("güncel değil", artifact_accept_block(self._ARTIFACTS[1]))
        self.assertIn("doğrulanmadı", artifact_accept_block({"fresh": True, "derived_status": "draft"}))
        text = artifact_content_text(self._ARTIFACTS[0])
        for part in ("Tür: research_summary", "Başlık: Bulgular", "Özet metni", "findings:", "  - f2", "open_questions:", "  (boş)"):
            self.assertIn(part, text)
        summary = {"delegations": [
            {"specialist_task": {"id": "task_s"}, "artifacts": [{"derived_status": "validated"}]},
            {"specialist_task": {"id": "task_t"}, "artifacts": [{"derived_status": "accepted"}]},
            {"specialist_task": None, "artifacts": []},
            {"specialist_task": {"id": "task_s"}, "artifacts": [{"derived_status": "draft"}]},
        ]}
        self.assertEqual(specialists_with_undecided_artifacts(summary), ["task_s"])
        self.assertEqual(specialists_with_undecided_artifacts(None), [])

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_artifact_decision_dialog_rules(self, mock_warning):
        dialog = ArtifactDecisionDialog(self._ARTIFACTS)
        try:
            # Decided artifacts are not offered.
            self.assertEqual([a["artifact_id"] for a in dialog.artifacts], ["a1", "a2"])
            self.assertIn("Özet metni", dialog.content_view.toPlainText())
            self.assertTrue(dialog.accept_radio.isEnabled())
            self.assertEqual(dialog.decision(), "accepted")
            # A stale artifact can only be rejected.
            dialog.artifact_combo.setCurrentIndex(1)
            self.assertFalse(dialog.accept_radio.isEnabled())
            self.assertEqual(dialog.decision(), "rejected")
            self.assertIn("güncel değil", dialog.lbl_block.text())
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), 0)
            dialog.reason_text.setPlainText("z" * (ARTIFACT_REASON_MAX_CHARS + 1))
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), 0)
            self.assertEqual(mock_warning.call_count, 2)
            dialog.reason_text.setPlainText(" kaynak değişti ")
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), QDialog.Accepted)
            self.assertEqual(dialog.selected_artifact(), ("task_s", "a2"))
            self.assertEqual(dialog.get_reason(), "kaynak değişti")
        finally:
            dispose_widget(dialog)

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.information")
    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    @patch("virtuoso.ui.desktop.main_window.ArtifactDecisionDialog")
    def test_drawer_artifact_decision_flow(self, mock_dialog, mock_critical, mock_info):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            detail = {"id": "task_p", "project": "inventory-proj", "status": "running", "delegation_proposal_count": 1}
            summary = {"delegations": [{"delegation_id": "d1", "derived_status": "awaiting_artifact",
                                        "specialist_task": {"id": "task_s", "agent": "claude-code", "status": "succeeded"},
                                        "artifacts": [{"artifact_id": "a1", "derived_status": "validated", "fresh": True}]}]}
            window._handle_task_detail_loaded(
                (detail, {"content": ""}, "inventory-proj", "task_p", window._task_request_id, "", (summary, None))
            )
            self.assertFalse(window.btn_artifact_decide.isHidden())
            window.selected_project, window.selected_task_id = "inventory-proj", "task_p"
            self.mock_client.get_task.return_value = detail
            self.mock_client.get_task_logs.return_value = {"content": ""}
            self.mock_client.get_task_delegations.return_value = summary

            # Without permission the dialog never opens.
            self.mock_client.get_task_artifacts.return_value = {"artifacts": self._ARTIFACTS[:1], "can_decide": False}
            window.btn_artifact_decide.click()
            self._drain_workers(window)
            mock_dialog.assert_not_called()
            mock_info.assert_called_once()

            self.mock_client.get_task_artifacts.return_value = {"artifacts": self._ARTIFACTS[:1], "can_decide": True}
            dialog = mock_dialog.return_value
            dialog.artifacts = self._ARTIFACTS[:1]
            dialog.exec.return_value = QDialog.Accepted
            dialog.selected_artifact.return_value = ("task_s", "a1")
            dialog.decision.return_value = "accepted"
            dialog.get_reason.return_value = ""
            self.mock_client.get_task.reset_mock()
            window.btn_artifact_decide.click()
            self._drain_workers(window)
            self.mock_client.get_task_artifacts.assert_called_with("inventory-proj", "task_s")
            passed = mock_dialog.call_args[0][0]
            self.assertEqual(passed[0]["task_id"], "task_s")
            self.mock_client.decide_artifact.assert_called_once_with("inventory-proj", "task_s", "a1", "accepted", "")
            self.mock_client.get_task.assert_called_once_with("inventory-proj", "task_p")

            secret = "ghp_" + "H" * 36
            self.mock_client.decide_artifact.side_effect = ApiError(409, f"artifact_not_fresh_and_valid {secret}")
            window.btn_artifact_decide.click()
            self._drain_workers(window)
            mock_critical.assert_called_once()
            self.assertNotIn(secret, mock_critical.call_args[0][2])

            # Another selected task: nothing is fetched or decided.
            self.mock_client.get_task_artifacts.reset_mock()
            window.selected_task_id = "task_other"
            window._decide_artifact()
            self._drain_workers(window)
            self.mock_client.get_task_artifacts.assert_not_called()
        finally:
            self._drain_workers(window)
            dispose_widget(window)
            self.app.processEvents()

    _CONTINUABLE = {
        "can_continue": True,
        "delegations": [
            {"delegation_id": "d1", "title": "Araştırma", "derived_status": "completed",
             "specialist_task": {"id": "task_s", "agent": "claude-code", "human_review_accepted": True},
             "artifacts": [
                 {"artifact_id": "a1", "title": "Bulgular", "artifact_type": "research_summary", "derived_status": "accepted", "fresh": True},
                 {"artifact_id": "a2", "title": "Eski", "artifact_type": "generic_note", "derived_status": "accepted", "fresh": False},
                 {"artifact_id": "a3", "title": "Ret", "artifact_type": "generic_note", "derived_status": "rejected", "fresh": True},
             ]},
            {"delegation_id": "d2", "title": "İnceleme bekliyor", "derived_status": "awaiting_artifact",
             "specialist_task": {"id": "task_t", "agent": "codex", "human_review_accepted": False},
             "artifacts": [{"artifact_id": "b1", "derived_status": "accepted", "fresh": True}]},
        ],
    }

    def test_continuation_choices_mirror_daemon_checks(self):
        self.assertEqual(
            continuation_choices(self._CONTINUABLE),
            [("d1", "Araştırma · uzman: claude-code", [("a1", "Bulgular · research_summary")])],
        )
        self.assertEqual(continuation_choices(dict(self._CONTINUABLE, can_continue=False)), [])
        self.assertEqual(continuation_choices(None), [])

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_continuation_dialog_rules(self, mock_warning):
        choices = [
            ("d1", "Araştırma", [("a1", "Bulgular"), ("a4", "Ek")]),
            ("d5", "Sözleşme", [("c1", "Arayüz")]),
        ]
        dialog = ContinuationDialog(choices)
        try:
            self.assertEqual(dialog.selected_artifact_ids(), ["a1", "a4"])
            self.assertFalse(dialog.carry_source_snapshot())
            dialog.delegation_combo.setCurrentIndex(1)
            self.assertEqual(dialog.selected_artifact_ids(), ["c1"])
            dialog.artifact_checks[0].setChecked(False)
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), 0)
            dialog.artifact_checks[0].setChecked(True)
            dialog.instruction_text.setPlainText("i" * (CONTINUATION_INSTRUCTION_MAX_CHARS + 1))
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), 0)
            self.assertEqual(mock_warning.call_count, 2)
            dialog.instruction_text.setPlainText("  Sözleşmeyi uygula  ")
            dialog.carry_check.setChecked(True)
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), QDialog.Accepted)
            self.assertEqual(
                (dialog.selected_delegation_id(), dialog.get_instruction(), dialog.carry_source_snapshot()),
                ("d5", "Sözleşmeyi uygula", True),
            )
        finally:
            dispose_widget(dialog)

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    @patch("virtuoso.ui.desktop.main_window.ContinuationDialog")
    def test_drawer_continuation_flow(self, mock_dialog, mock_critical):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            detail = {"id": "task_p", "project": "inventory-proj", "status": "succeeded", "delegation_proposal_count": 2}

            def load(summary):
                window._handle_task_detail_loaded(
                    (detail, {"content": ""}, "inventory-proj", "task_p", window._task_request_id, "", (summary, None))
                )

            load(dict(self._CONTINUABLE, can_continue=False))
            self.assertTrue(window.btn_continue_parent.isHidden())
            load(self._CONTINUABLE)
            self.assertFalse(window.btn_continue_parent.isHidden())
            self.assertIn("Değiştirerek onay", window.lbl_delegation_note.text())
            self.assertNotIn("devam ettirme", window.lbl_delegation_note.text())

            window.selected_project, window.selected_task_id = "inventory-proj", "task_p"
            self.mock_client.get_task.return_value = detail
            self.mock_client.get_task_logs.return_value = {"content": ""}
            self.mock_client.get_task_delegations.return_value = self._CONTINUABLE
            dialog = mock_dialog.return_value
            dialog.exec.return_value = QDialog.Rejected
            window.btn_continue_parent.click()
            self._drain_workers(window)
            self.mock_client.continue_parent.assert_not_called()

            dialog.exec.return_value = QDialog.Accepted
            dialog.selected_delegation_id.return_value = "d1"
            dialog.selected_artifact_ids.return_value = ["a1"]
            dialog.get_instruction.return_value = ""
            dialog.carry_source_snapshot.return_value = True
            self.mock_client.get_task.reset_mock()
            window.btn_continue_parent.click()
            self._drain_workers(window)
            self.mock_client.continue_parent.assert_called_once_with(
                "inventory-proj", "task_p", "d1", ["a1"], None, carry_source_snapshot=True
            )
            self.mock_client.get_task.assert_called_once_with("inventory-proj", "task_p")
            self.assertIn("yeni deneme kuyrukta", window.status_bar.currentMessage())

            secret = "ghp_" + "J" * 36
            self.mock_client.continue_parent.side_effect = ApiError(409, f"specialist_not_human_accepted {secret}")
            window.btn_continue_parent.click()
            self._drain_workers(window)
            mock_critical.assert_called_once()
            self.assertNotIn(secret, mock_critical.call_args[0][2])

            self.mock_client.continue_parent.reset_mock()
            mock_dialog.reset_mock()
            window.selected_task_id = "task_other"
            window._continue_parent()
            mock_dialog.assert_not_called()
        finally:
            self._drain_workers(window)
            dispose_widget(window)
            self.app.processEvents()

    def test_log_filtering(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            window.raw_logs_content = "Line 1: init\nLine 2: error found\nLine 3: finished"
            window.log_filter_input.setText("error")
            window._filter_logs()

            self.assertEqual(window.log_text_edit.toPlainText(), "Line 2: error found")

            # Clear filter
            window.log_filter_input.setText("")
            window._filter_logs()
            self.assertIn("Line 1: init", window.log_text_edit.toPlainText())
        finally:
            dispose_widget(window)

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_rework_dialog_validation(self, mock_msg_warning):
        dialog = ReworkDialog("task_1")
        self.addCleanup(dispose_widget, dialog)
        # Empty reason should not validate
        dialog.reason_text.setPlainText("   ")
        dialog._validate_and_accept()
        mock_msg_warning.assert_called_once()
        self.assertNotEqual(dialog.result(), ReworkDialog.Accepted)

        # Non-empty reason validates
        dialog.reason_text.setPlainText("Missing stock check")
        dialog._validate_and_accept()
        self.assertEqual(dialog.result(), ReworkDialog.Accepted)
        self.assertEqual(dialog.get_reason(), "Missing stock check")

    def test_publish_dialog_safety_guards(self):
        self.mock_client.create_publish_proposal.return_value = {
            "publish_id": "pub_101",
            "status": "proposed",
        }
        self.mock_client.preflight_publish.return_value = {
            "publish_id": "pub_101",
            "status": "ready",
            "preflight_result": {
                "changed_files": ["app.py"],
                "conflicted_files": [],
                "insertions": 2,
                "deletions": 0,
            },
            "integration_validation_id": "val_101",
            "failure_reason": None,
        }

        dialog = PublishDialog(self.mock_client, "inventory-proj", "task_1")
        self.addCleanup(dispose_widget, dialog)

        # Before preflight and without checkbox, Publish button MUST be disabled
        self.assertFalse(dialog.publish_btn.isEnabled())

        # Checkbox checked but no preflight yet -> still disabled
        dialog.confirm_checkbox.setChecked(True)
        self.assertFalse(dialog.publish_btn.isEnabled())

        # Run preflight
        dialog._run_preflight()
        self.assertEqual(dialog.publish_id, "pub_101")
        self.assertIn("EVET", dialog.preflight_status.toPlainText())
        self.assertIn("app.py", dialog.preflight_status.toPlainText())

        # Now that preflight passed and checkbox is checked, Publish button is enabled
        self.assertTrue(dialog.publish_btn.isEnabled())

        # Uncheck checkbox -> button becomes disabled again
        dialog.confirm_checkbox.setChecked(False)
        self.assertFalse(dialog.publish_btn.isEnabled())

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_publish_dialog_preflight_failure_negative(self, mock_warning):
        self.mock_client.create_publish_proposal.return_value = {
            "publish_id": "pub_fail_1",
            "status": "proposed",
        }
        self.mock_client.preflight_publish.return_value = {
            "publish_id": "pub_fail_1",
            "status": "conflicted",
            "preflight_result": {"conflicted_files": ["file1.py"]},
            "failure_reason": "publish_conflicted",
        }

        dialog = PublishDialog(self.mock_client, "inventory-proj", "task_1")
        self.addCleanup(dispose_widget, dialog)
        dialog.confirm_checkbox.setChecked(True)
        dialog._run_preflight()

        # Invariant: publish_id and preflight_passed MUST be cleared
        self.assertIsNone(dialog.publish_id)
        self.assertFalse(dialog.preflight_passed)
        # Publish button MUST remain disabled even when checkbox is checked
        self.assertFalse(dialog.publish_btn.isEnabled())
        mock_warning.assert_called_once()
        self.assertIn("publish_conflicted", mock_warning.call_args.args[2])

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.critical")
    def test_publish_dialog_preflight_exception_negative(self, mock_critical):
        self.mock_client.create_publish_proposal.return_value = {
            "publish_id": "pub_err_1",
            "status": "proposed",
        }
        self.mock_client.preflight_publish.side_effect = RuntimeError("Daemon network drop")

        dialog = PublishDialog(self.mock_client, "inventory-proj", "task_1")
        self.addCleanup(dispose_widget, dialog)
        dialog.confirm_checkbox.setChecked(True)
        dialog._run_preflight()

        self.assertIsNone(dialog.publish_id)
        self.assertFalse(dialog.preflight_passed)
        self.assertFalse(dialog.publish_btn.isEnabled())
        mock_critical.assert_called_once()

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_publish_dialog_target_branch_change_invalidates(self, mock_warning):
        self.mock_client.create_publish_proposal.return_value = {
            "publish_id": "pub_ok_1",
            "status": "proposed",
        }
        self.mock_client.preflight_publish.return_value = {
            "publish_id": "pub_ok_1",
            "status": "ready",
            "preflight_result": {"changed_files": ["a.py"], "conflicted_files": []},
            "failure_reason": None,
        }

        dialog = PublishDialog(self.mock_client, "inventory-proj", "task_1")
        self.addCleanup(dispose_widget, dialog)
        dialog.confirm_checkbox.setChecked(True)
        dialog._run_preflight()

        # Initially enabled because preflight succeeded for 'master'
        self.assertTrue(dialog.publish_btn.isEnabled())
        self.assertEqual(dialog.publish_id, "pub_ok_1")

        # Operator modifies the target branch
        dialog.target_branch_input.setText("staging-branch")

        # Invariant: publish_id and preflight_passed MUST be immediately invalidated
        self.assertIsNone(dialog.publish_id)
        self.assertFalse(dialog.preflight_passed)
        self.assertFalse(dialog.publish_btn.isEnabled())
        self.assertIn("Hedef dal değiştirildi", dialog.preflight_status.toPlainText())

        # Calling _execute_publish directly must fail GUI invariant check
        dialog._execute_publish()
        mock_warning.assert_called_once()
        self.mock_client.execute_publish.assert_not_called()

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    @patch("virtuoso.ui.desktop.main_window.QMessageBox.information")
    @patch("virtuoso.ui.desktop.main_window.ReworkDialog.exec")
    @patch("virtuoso.ui.desktop.main_window.ReworkDialog.get_reason")
    def test_main_window_rework_and_reject_actions(self, mock_get_reason, mock_exec, mock_info, mock_critical):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            window.selected_project = "inventory-proj"
            window.selected_task_id = "task_1"

            mock_exec.return_value = ReworkDialog.Accepted
            mock_get_reason.return_value = "Needs rework"

            # Test request rework
            window._request_rework()
            # Test reject task
            mock_get_reason.return_value = "Task rejected"
            window._reject_task()

            if hasattr(window, "thread_pool") and window.thread_pool:
                window.thread_pool.waitForDone(5000)
            self.app.processEvents()
            self.mock_client.rework_task.assert_called_once_with("inventory-proj", "task_1", "Needs rework")
            self.mock_client.reject_task.assert_called_once_with("inventory-proj", "task_1", "Task rejected")
        finally:
            dispose_widget(window)
            if hasattr(window, "thread_pool") and window.thread_pool:
                window.thread_pool.waitForDone(1000)
            self.app.processEvents()

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_accept_dialog_reason_is_optional_and_bounded(self, mock_warning):
        """#61: blank reason accepts as None, filled reason is stripped, >2000 is refused."""
        dialog = AcceptDialog("task_1")
        self.addCleanup(dispose_widget, dialog)
        # Never pre-filled (e.g. with an advisory summary).
        self.assertEqual(dialog.reason_text.toPlainText(), "")

        dialog.reason_text.setPlainText("   \n ")
        dialog._validate_and_accept()
        mock_warning.assert_not_called()
        self.assertEqual(dialog.result(), AcceptDialog.Accepted)
        self.assertIsNone(dialog.get_reason())

        dialog.setResult(0)
        dialog.reason_text.setPlainText("x" * (ACCEPT_REASON_MAX_CHARS + 1))
        dialog._validate_and_accept()
        mock_warning.assert_called_once()
        self.assertNotEqual(dialog.result(), AcceptDialog.Accepted)

        dialog.reason_text.setPlainText("  " + "x" * ACCEPT_REASON_MAX_CHARS + "  ")
        dialog._validate_and_accept()
        self.assertEqual(dialog.result(), AcceptDialog.Accepted)
        self.assertEqual(dialog.get_reason(), "x" * ACCEPT_REASON_MAX_CHARS)

        dialog.setResult(0)
        dialog.reason_text.setPlainText("  Looks good  ")
        dialog._validate_and_accept()
        self.assertEqual(dialog.result(), AcceptDialog.Accepted)
        self.assertEqual(dialog.get_reason(), "Looks good")

    def test_accept_dialog_cancel_rejects(self):
        dialog = AcceptDialog("task_1")
        self.addCleanup(dispose_widget, dialog)
        dialog.reason_text.setPlainText("typed but cancelled")
        dialog.reject()
        self.assertEqual(dialog.result(), AcceptDialog.Rejected)

    def _run_main_window_accept(self, exec_result, reason):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.selected_project = "inventory-proj"
        window.selected_task_id = "task_1"
        with patch("virtuoso.ui.desktop.main_window.AcceptDialog.exec", return_value=exec_result), \
                patch("virtuoso.ui.desktop.main_window.AcceptDialog.get_reason", return_value=reason):
            window._accept_task()
        window.thread_pool.waitForDone(5000)
        self.app.processEvents()
        return window

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    @patch("virtuoso.ui.desktop.main_window.QMessageBox.information")
    def test_main_window_accept_sends_reason(self, mock_info, mock_critical):
        self._run_main_window_accept(AcceptDialog.Accepted, "Looks good")
        self.mock_client.accept_task.assert_called_once_with("inventory-proj", "task_1", "Looks good")
        mock_critical.assert_not_called()

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    @patch("virtuoso.ui.desktop.main_window.QMessageBox.information")
    def test_main_window_accept_without_reason(self, mock_info, mock_critical):
        self._run_main_window_accept(AcceptDialog.Accepted, None)
        self.mock_client.accept_task.assert_called_once_with("inventory-proj", "task_1", None)
        mock_critical.assert_not_called()

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    def test_main_window_accept_cancel_sends_nothing(self, mock_critical):
        self._run_main_window_accept(AcceptDialog.Rejected, "ignored")
        self.mock_client.accept_task.assert_not_called()
        mock_critical.assert_not_called()

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    def test_main_window_accept_shows_daemon_400(self, mock_critical):
        self.mock_client.accept_task.side_effect = ApiError(400, "Review reason exceeds 2000 characters")
        self._run_main_window_accept(AcceptDialog.Accepted, "too long")
        mock_critical.assert_called_once()
        title, message = mock_critical.call_args.args[1:3]
        self.assertEqual(title, "Kabul Hatası")
        self.assertIn("Review reason exceeds 2000 characters", message)

    def _drain_workers(self, window):
        # Deliver queued worker results while the window is alive, so no
        # callback reaches a deleted widget after dispose (#92 hygiene).
        for _ in range(3):
            window.thread_pool.waitForDone(5000)
            self.app.processEvents()

    def test_task_selection_settles_without_endless_refetch(self):
        """#92: one selection must not keep the worker pool busy forever.

        The Live Execution list used to re-announce its selection on every
        refresh, so detail load → sessions fetch → list refresh → detail load
        never stopped and a closing window always had results in flight.
        """
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            window._handle_fetch_success(
                ({"status": "ok"}, ["inventory-proj"], self.mock_client.list_tasks.return_value),
                silent=True,
            )
            self.mock_client.list_sessions.return_value = {
                "sessions": [], "total": 0, "offset": 0, "limit": 50,
            }
            self.mock_client.get_task.reset_mock()
            window._on_jump_to_task("task_1")
            for _ in range(8):
                window.thread_pool.waitForDone(5000)
                self.app.processEvents()
            self.assertEqual(window.thread_pool.activeThreadCount(), 0)
            self.assertLessEqual(self.mock_client.get_task.call_count, 2)
        finally:
            self._drain_workers(window)
            dispose_widget(window)

    def test_closing_window_forgets_workers_the_pool_dropped(self):
        """#92: workers removed by ``QThreadPool.clear()`` never finish; keep none."""
        from virtuoso.ui.desktop.worker import AsyncWorker

        ran = AsyncWorker(lambda: None)
        dropped = AsyncWorker(lambda: None)
        ran.started_running = True
        try:
            AsyncWorker.discard_unstarted()
            self.assertIn(ran, AsyncWorker._active_workers)
            self.assertNotIn(dropped, AsyncWorker._active_workers)
        finally:
            AsyncWorker._active_workers.discard(ran)
            AsyncWorker._active_workers.discard(dropped)

        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            with patch.object(window.thread_pool, "start"):
                window._async_fetch_data()  # queued but never run
            pending = [w for w in AsyncWorker._active_workers if not w.started_running]
            self.assertTrue(pending)
            window.close()
            self.assertFalse([w for w in AsyncWorker._active_workers if w in pending])
        finally:
            dispose_widget(window)

    def _load_lifecycle_detail(self, window, task_id, status):
        detail = {
            "id": task_id,
            "project": "inventory-proj",
            "status": status,
            "agent": "codex",
            "attempt": 1,
            "created_at": "2026-12-01T12:00:00Z",
        }
        window.selected_project = "inventory-proj"
        window.selected_task_id = task_id
        window._handle_task_detail_loaded(
            (detail, {"content": ""}, "inventory-proj", task_id, window._task_request_id, "")
        )

    def test_lifecycle_actions_follow_daemon_status_rules(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            self.assertFalse(window.act_cancel_task.isEnabled())
            self.assertFalse(window.act_retry_task.isEnabled())
            self.assertFalse(window.act_resume_task.isEnabled())
            # (cancel, retry, resume) per status, matching TaskStore transitions.
            expected = {
                "running": (True, False, False),
                "cancel_requested": (False, False, False),
                "failed": (False, True, False),
                "blocked": (False, True, True),
                "cancelled": (False, False, True),
                "queued": (False, False, False),
                "review_pending": (False, False, False),
                "succeeded": (False, False, False),
                "TaskStatus.RUNNING": (True, False, False),
            }
            for status, flags in expected.items():
                with self.subTest(status=status):
                    self._load_lifecycle_detail(window, "task_1", status)
                    self.assertEqual(
                        (
                            window.act_cancel_task.isEnabled(),
                            window.act_retry_task.isEnabled(),
                            window.act_resume_task.isEnabled(),
                        ),
                        flags,
                    )
        finally:
            self._drain_workers(window)
            dispose_widget(window)
            self.app.processEvents()

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    @patch("virtuoso.ui.desktop.main_window.QMessageBox.information")
    @patch("virtuoso.ui.desktop.main_window.QMessageBox.question")
    def test_lifecycle_actions_confirm_and_call_daemon(self, mock_question, mock_info, mock_critical):
        from PySide6.QtWidgets import QMessageBox

        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            # Declined confirmation sends nothing.
            self._load_lifecycle_detail(window, "task_1", "running")
            mock_question.return_value = QMessageBox.No
            window.act_cancel_task.trigger()
            window.thread_pool.waitForDone(5000)
            self.mock_client.cancel_task.assert_not_called()

            mock_question.return_value = QMessageBox.Yes
            window.act_cancel_task.trigger()
            self._load_lifecycle_detail(window, "task_2", "failed")
            window.act_retry_task.trigger()
            self._load_lifecycle_detail(window, "task_3", "cancelled")
            window.act_resume_task.trigger()
            window.thread_pool.waitForDone(5000)
            self.app.processEvents()

            self.mock_client.cancel_task.assert_called_once_with("inventory-proj", "task_1")
            self.mock_client.retry_task.assert_called_once_with("inventory-proj", "task_2")
            self.mock_client.resume_task.assert_called_once_with("inventory-proj", "task_3")
            mock_critical.assert_not_called()
        finally:
            self._drain_workers(window)
            dispose_widget(window)
            window.thread_pool.waitForDone(1000)
            self.app.processEvents()

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.question")
    def test_lifecycle_action_ignores_stale_selection(self, mock_question):
        from PySide6.QtWidgets import QMessageBox

        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            mock_question.return_value = QMessageBox.Yes
            self._load_lifecycle_detail(window, "task_1", "running")
            self.assertTrue(window.act_cancel_task.isEnabled())
            # Operator selects another task before its detail has loaded.
            window.selected_task_id = "task_other"
            window.task_more_menu.aboutToShow.emit()
            self.assertFalse(window.act_cancel_task.isEnabled())
            window._run_lifecycle_action("cancel")
            window.thread_pool.waitForDone(5000)
            self.mock_client.cancel_task.assert_not_called()
            mock_question.assert_not_called()
        finally:
            self._drain_workers(window)
            dispose_widget(window)
            window.thread_pool.waitForDone(1000)
            self.app.processEvents()

    def test_read_only_publish_not_applicable_disables_publish_buttons_with_exact_tooltip(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            read_only_detail = {
                "id": "task_ro",
                "project": "inventory-proj",
                "status": "succeeded",
                "agent": "codex",
                "attempt": 1,
                "created_at": "2026-11-23T12:00:00Z",
                "publish": None,
                "publish_status": "publish_not_applicable_read_only",
                "publish_proposal_available": False,
                "publish_ready": False,
            }
            window._handle_task_detail_loaded(
                (read_only_detail, {"content": ""}, "inventory-proj", "task_ro", window._task_request_id, "")
            )
            self.assertFalse(window.btn_publish.isEnabled())
            self.assertEqual(window.btn_publish.toolTip(), "Read-only task: nothing to publish")
            self.assertFalse(window.reviews_view.btn_publish.isEnabled())
            self.assertEqual(
                window.reviews_view.btn_publish.toolTip(),
                "Read-only task: nothing to publish",
            )

            mutating_detail = {
                "id": "task_mut",
                "project": "inventory-proj",
                "status": "succeeded",
                "agent": "codex",
                "attempt": 1,
                "created_at": "2026-11-23T12:05:00Z",
                "publish": None,
                "publish_status": None,
                "publish_proposal_available": True,
                "publish_ready": False,
            }
            window._handle_task_detail_loaded(
                (mutating_detail, {"content": ""}, "inventory-proj", "task_mut", window._task_request_id, "")
            )
            self.assertTrue(window.btn_publish.isEnabled())
            self.assertEqual(window.btn_publish.toolTip(), "Yayınlama (publish) penceresini aç")
            self.assertTrue(window.reviews_view.btn_publish.isEnabled())
            self.assertEqual(window.reviews_view.btn_publish.toolTip(), "")
        finally:
            dispose_widget(window)
            if hasattr(window, "thread_pool") and window.thread_pool:
                window.thread_pool.waitForDone(1000)
            self.app.processEvents()

    @staticmethod
    def _review_detail(task_id="task_ws", *, ws_status="completed", review_status="pending",
                       validation_status="passed", snapshot=None, workspace=True):
        detail = {
            "id": task_id, "project": "inventory-proj", "status": "review_pending",
            "agent": "codex", "attempt": 1, "created_at": "2026-12-02T10:00:00Z",
            "review": {"status": review_status, "snapshot_commit": None},
            "validation": {"status": validation_status, "checks": []},
        }
        if workspace:
            detail["workspace"] = {
                "workspace_id": f"ws_{task_id}", "status": ws_status,
                "snapshot_commit": snapshot, "base_revision": "abc", "branch": "b",
            }
        return detail

    def test_workspace_action_state_mirrors_daemon_preconditions(self):
        d = self._review_detail
        cases = {
            "pending review, passed": (d(), (True, True)),
            "in_review": (d(review_status="in_review"), (True, True)),
            "validation not_required": (d(validation_status="not_required"), (True, True)),
            "validation failed": (d(validation_status="failed"), (True, False)),
            "validation running": (d(validation_status="running"), (True, False)),
            "workspace in use": (d(ws_status="in_use"), (False, True)),
            "review accepted": (d(review_status="accepted"), (False, True)),
            "snapshot taken": (d(snapshot="deadbeef"), (False, False)),
            "no workspace": (d(workspace=False), (False, False)),
        }
        for name, (detail, expected) in cases.items():
            with self.subTest(name):
                state = workspace_action_state(detail)
                self.assertEqual((state["revalidate"][0], state["snapshot"][0]), expected)
                for enabled, tip in state.values():
                    self.assertTrue(tip)
        review_snapshot = d()
        review_snapshot["review"]["snapshot_commit"] = "cafe"
        state = workspace_action_state(review_snapshot)
        self.assertEqual((state["revalidate"][0], state["snapshot"][0]), (False, False))
        self.assertEqual(
            workspace_action_state({"workspace": "x", "review": "y"})["snapshot"][0], False
        )

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    def test_review_studio_workspace_actions_call_daemon_and_reload(self, mock_critical):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        panel = window.reviews_view.studio_panel
        try:
            self.assertFalse(panel.btn_revalidate.isEnabled())
            self.assertFalse(panel.btn_snapshot.isEnabled())

            detail = self._review_detail("task_ws")
            window.selected_project, window.selected_task_id = "inventory-proj", "task_ws"
            window._handle_task_detail_loaded(
                (detail, {"content": ""}, "inventory-proj", "task_ws", window._task_request_id, "")
            )
            self.assertTrue(panel.btn_revalidate.isEnabled())
            self.assertTrue(panel.btn_snapshot.isEnabled())

            # Busy: both buttons off until the daemon answers.
            panel.set_workspace_action_busy("snapshot")
            self.assertFalse(panel.btn_revalidate.isEnabled())
            self.assertFalse(panel.btn_snapshot.isEnabled())
            self.assertEqual(panel.btn_snapshot.text(), "Alınıyor…")
            panel.set_workspace_action_busy(None)
            self.assertEqual(panel.btn_snapshot.text(), "Snapshot al")
            self.assertTrue(panel.btn_snapshot.isEnabled())

            self.mock_client.revalidate_workspace.return_value = {"status": "passed"}
            self.mock_client.snapshot_workspace.return_value = {"commit": "0123456789abcdef", "created": True}
            # The reload after each action returns the same reviewable task.
            self.mock_client.get_task.reset_mock()
            self.mock_client.get_task.return_value = detail
            self.mock_client.get_task_logs.return_value = {"content": ""}
            self.mock_client.get_workspace_diff.return_value = ""
            panel.btn_revalidate.click()
            self._drain_workers(window)
            panel.btn_snapshot.click()
            self._drain_workers(window)
            self.mock_client.revalidate_workspace.assert_called_once_with("inventory-proj", "ws_task_ws")
            self.mock_client.snapshot_workspace.assert_called_once_with("inventory-proj", "ws_task_ws")
            # Each success reloads the still-selected task so the card shows the result.
            self.assertGreaterEqual(self.mock_client.get_task.call_count, 2)
            self.assertIn("Snapshot alındı: 0123456789ab", window.status_bar.currentMessage())
            mock_critical.assert_not_called()

            # A daemon refusal is shown redacted and the buttons come back.
            secret = "ghp_" + "B" * 36
            self.mock_client.snapshot_workspace.side_effect = ApiError(
                409, f"validation_stale {secret}", {"detail": "validation_stale"}
            )
            window._handle_task_detail_loaded(
                (detail, {"content": ""}, "inventory-proj", "task_ws", window._task_request_id, "")
            )
            panel.btn_snapshot.click()
            self._drain_workers(window)
            mock_critical.assert_called_once()
            self.assertEqual(mock_critical.call_args[0][1], "Snapshot Alınamadı")
            self.assertNotIn(secret, mock_critical.call_args[0][2])
            self.assertTrue(panel.btn_snapshot.isEnabled())

            # A task that is no longer selected is not acted on.
            self.mock_client.revalidate_workspace.reset_mock()
            window.selected_task_id = "other_task"
            window._run_workspace_action("revalidate")
            self._drain_workers(window)
            self.mock_client.revalidate_workspace.assert_not_called()
        finally:
            self._drain_workers(window)
            dispose_widget(window)
            self.app.processEvents()

    def test_read_only_report_display_states(self):
        na = {"publish_status": "publish_not_applicable_read_only"}
        self.assertIsNone(read_only_report_display({"publish_status": None}))
        self.assertIsNone(read_only_report_display({}))
        # Read-only task without a report, or with a malformed one: honest empty state.
        for detail in (
            na,
            {**na, "read_only_report": None},
            {**na, "read_only_report": "text"},
            {**na, "read_only_report": {"attempt": 1, "text": 42}},
            {"read_only_report": {"attempt": 1}},
        ):
            self.assertEqual(read_only_report_display(detail), (READ_ONLY_REPORT_MISSING, ""))
        self.assertEqual(
            read_only_report_display({**na, "read_only_report": {"attempt": 2, "text": ""}}),
            ("Deneme 2 · " + READ_ONLY_REPORT_EMPTY, ""),
        )
        self.assertEqual(
            read_only_report_display({"read_only_report": {
                "attempt": 1, "text": "Bulgu: tamam", "truncated": False,
                "shown_chars": 12, "total_chars": 12,
            }}),
            ("Deneme 1 · redakte · 12 karakter", "Bulgu: tamam"),
        )
        # The daemon's own truncation is reported with its total.
        self.assertEqual(
            read_only_report_display({"read_only_report": {
                "attempt": True, "text": "abcde", "truncated": True,
                "shown_chars": 5, "total_chars": 30000,
            }}),
            ("redakte · ilk 5 / 30.000 karakter", "abcde"),
        )

    def test_read_only_report_display_redacts_and_bounds_client_side(self):
        secret = "ghp_" + "A" * 36
        meta, text = read_only_report_display({"read_only_report": {
            "attempt": 1, "text": f"token={secret}\nsonuç", "truncated": False,
        }})
        self.assertNotIn(secret, text)
        self.assertIn("sonuç", text)
        self.assertTrue(meta.startswith("Deneme 1 · redakte · "))

        long_text = "x" * (READ_ONLY_REPORT_DISPLAY_MAX_CHARS + 50)
        meta, text = read_only_report_display({"read_only_report": {
            "attempt": 1, "text": long_text, "truncated": False,
            "total_chars": len(long_text),
        }})
        self.assertEqual(len(text), READ_ONLY_REPORT_DISPLAY_MAX_CHARS)
        self.assertEqual(meta, "Deneme 1 · redakte · ilk 20.000 / 20.050 karakter")

    def test_drawer_shows_read_only_report_only_for_read_only_tasks(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            base = {
                "project": "inventory-proj", "status": "succeeded", "agent": "codex",
                "attempt": 1, "created_at": "2026-11-23T12:00:00Z", "publish": None,
            }

            def load(detail):
                window._handle_task_detail_loaded(
                    (detail, {"content": ""}, "inventory-proj", detail["id"], window._task_request_id, "")
                )

            self.assertTrue(window.report_section.isHidden())
            load({**base, "id": "task_ro", "publish_status": "publish_not_applicable_read_only",
                  "read_only_report": {"attempt": 1, "text": "Analiz sonucu", "truncated": False,
                                       "shown_chars": 13, "total_chars": 13}})
            self.assertFalse(window.report_section.isHidden())
            self.assertFalse(window.report_view.isHidden())
            self.assertEqual(window.report_view.text(), "Analiz sonucu")
            self.assertTrue(window.report_view.isReadOnly())
            self.assertEqual(window.lbl_report_meta.text(), "Deneme 1 · redakte · 13 karakter")

            # The next task's detail never keeps the previous report.
            load({**base, "id": "task_mut", "publish_status": None})
            self.assertTrue(window.report_section.isHidden())
            self.assertEqual(window.report_view.text(), "")

            load({**base, "id": "task_ro2", "publish_status": "publish_not_applicable_read_only"})
            self.assertFalse(window.report_section.isHidden())
            self.assertTrue(window.report_view.isHidden())
            self.assertEqual(window.lbl_report_meta.text(), READ_ONLY_REPORT_MISSING)
        finally:
            dispose_widget(window)
            if hasattr(window, "thread_pool") and window.thread_pool:
                window.thread_pool.waitForDone(1000)
            self.app.processEvents()

    # ---- #113: Settings reconnect, policy baseline, box_evidence badge ----

    def test_connection_target_validation(self):
        self.assertEqual(
            connection_target(" http://127.0.0.1:8000 ", " /run/user/1000/virtuoso/control.sock "),
            ("http://127.0.0.1:8000", "/run/user/1000/virtuoso/control.sock"),
        )
        self.assertEqual(connection_target("https://host.test:9443", ""), ("https://host.test:9443", None))
        for url, sock in (("ftp://host", ""), ("127.0.0.1:8000", ""), ("http://", ""), ("", "relative.sock")):
            with self.assertRaises(ValueError):
                connection_target(url, sock)

    def test_policy_display_only_shows_known_values(self):
        self.assertEqual(
            policy_display({"agent_policy_baseline": "desktop", "deployment_profile": "pilot", "agent_box": "required"}),
            {"agent_policy_baseline": "desktop", "deployment_profile": "pilot", "agent_box": "required"},
        )
        self.assertEqual(
            policy_display({"agent_policy_baseline": "/etc/secret", "agent_box": None}),
            dict.fromkeys(("agent_policy_baseline", "deployment_profile", "agent_box"), POLICY_UNKNOWN),
        )
        self.assertEqual(set(policy_display(None).values()), {POLICY_UNKNOWN})

    def test_settings_shows_policy_from_refresh(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            policy = {"agent_policy_baseline": "desktop", "deployment_profile": "desktop", "agent_box": "required"}
            result = ({"status": "ok"}, ["inventory-proj"], [], {}, None, None, {}, window._refresh_generation,
                      None, None, None, None, None, policy)
            window._handle_fetch_success(result, silent=True)
            view = window.settings_view
            self.assertEqual(view.lbl_policy_baseline.text(), "desktop")
            self.assertEqual(view.lbl_deployment_profile.text(), "desktop")
            self.assertEqual(view.lbl_agent_box.text(), "required")
            self.assertIn("ADR 0032", view.lbl_policy_note.text())

            window._handle_fetch_success(result[:13], silent=True)
            self.assertEqual(view.lbl_policy_baseline.text(), POLICY_UNKNOWN)
            self.assertIn("döndürmedi", view.lbl_policy_note.text())
        finally:
            dispose_widget(window)

    def test_settings_shows_release_from_refresh_and_warns_when_behind(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            view = window.settings_view
            head = "c" * 40
            release = {"installed": True, "commit": "a" * 40, "version": "a" * 12,
                       "previous": {"commit": "9" * 40, "version": "9" * 12},
                       "source_head": head, "behind": True, "commits_behind": 3}
            result = ({"status": "ok"}, ["inventory-proj"], [], {}, None, None, {}, window._refresh_generation,
                      None, None, None, None, None, None, release)
            window._handle_fetch_success(result, silent=True)
            self.assertEqual(view.lbl_release_version.text(), "a" * 12)
            self.assertEqual(view.lbl_release_previous.text(), "9" * 12)
            self.assertEqual(view.lbl_release_head.text(), "c" * 12)
            self.assertIn("geride (3 commit)", view.lbl_release_note.text())

            view.update_release({**release, "behind": False, "commits_behind": 0, "previous": None})
            self.assertEqual(view.lbl_release_previous.text(), "yok")
            self.assertIn("güncel", view.lbl_release_note.text())
            view.update_release({**release, "behind": None, "source_head": None})
            self.assertIn("karşılaştırılamadı", view.lbl_release_note.text())
            view.update_release({"installed": False})
            self.assertIn("Kurulu release yok", view.lbl_release_note.text())
            self.assertEqual(view.lbl_release_version.text(), POLICY_UNKNOWN)
            view.update_release(None)
            self.assertIn("döndürmedi", view.lbl_release_note.text())
            view.update_release({"installed": True, "version": "/home/someone/x", "source_head": "zz"})
            self.assertEqual(view.lbl_release_version.text(), POLICY_UNKNOWN)

            window._handle_fetch_success(result[:14], silent=True)
            self.assertIn("döndürmedi", view.lbl_release_note.text())
        finally:
            dispose_widget(window)

    def test_settings_release_error_is_redacted(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            view = window.settings_view
            view.update_release({"error": "HTTP 404 token=sk-ant-abcdefghijklmnopqrstuvwxyz0123"})
            self.assertIn("Sürüm okunamadı", view.lbl_release_note.text())
            self.assertNotIn("sk-ant-abcdefghijklmnopqrstuvwxyz0123", view.lbl_release_note.text())
        finally:
            dispose_widget(window)

    def test_settings_reconnect_switches_client_after_successful_probe(self):
        self.mock_client.reconfigure.side_effect = lambda url, sock: (
            setattr(self.mock_client, "socket_path", sock),
            setattr(self.mock_client, "is_uds", bool(sock)),
        )
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            view = window.settings_view
            view.socket_path_input.setText("/run/user/1000/virtuoso/control.sock")
            with patch("virtuoso.ui.desktop.main_window.DesktopApiClient") as probe_cls, \
                    patch.object(window, "refresh_all") as refresh:
                probe_cls.return_value.health.return_value = {"status": "ok"}
                view.btn_reconnect.click()
            probe_cls.assert_called_once_with(
                base_url="http://127.0.0.1:8000",
                socket_path="/run/user/1000/virtuoso/control.sock",
                timeout=3.0,
            )
            self.mock_client.reconfigure.assert_called_once_with(
                "http://127.0.0.1:8000", "/run/user/1000/virtuoso/control.sock"
            )
            refresh.assert_called_once()
            self.assertIn("Bağlandı", view.lbl_ping_result.text())
        finally:
            dispose_widget(window)

    def test_settings_reconnect_keeps_client_when_probe_fails_or_input_invalid(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            view = window.settings_view
            view.server_url_input.setText("http://127.0.0.1:59999")
            with patch("virtuoso.ui.desktop.main_window.DesktopApiClient") as probe_cls, \
                    patch.object(window, "refresh_all") as refresh:
                probe_cls.return_value.health.side_effect = OSError("refused token=sk-ant-abcdefghijklmnopqrstuvwxyz0123")
                view.btn_reconnect.click()
                self.assertIn("Bağlanılamadı", view.lbl_ping_result.text())
                self.assertNotIn("sk-ant-abcdefghijklmnopqrstuvwxyz0123", view.lbl_ping_result.text())

                probe_cls.reset_mock()
                view.server_url_input.setText("not-a-url")
                view.btn_reconnect.click()
                probe_cls.assert_not_called()
                self.assertIn("http://", view.lbl_ping_result.text())
            self.mock_client.reconfigure.assert_not_called()
            refresh.assert_not_called()
        finally:
            dispose_widget(window)

    def test_box_evidence_display_states(self):
        boxed = {"schema_version": 1, "box_mode": "required", "boxed": True, "box_runtime": "bwrap",
                 "box_network": "none", "run_home_isolated": True}
        unboxed = {"schema_version": 1, "box_mode": "off", "boxed": False, "box_runtime": None,
                   "box_network": None, "run_home_isolated": False}
        self.assertEqual(box_evidence_display({"runs": []})[0], BOX_EVIDENCE_NONE)
        self.assertEqual(box_evidence_display({"runs": [{"attempt": 1, "box_evidence": None}]})[0], BOX_EVIDENCE_NONE)
        text, _ = box_evidence_display({"runs": [{"attempt": 1, "box_evidence": unboxed},
                                                 {"attempt": 2, "box_evidence": boxed}]})
        self.assertEqual(text, "🔒 Kutulu · bwrap · ağ: none · run home izole")
        # The active run wins over a higher attempt number.
        text, _ = box_evidence_display({"state": {"active_run_id": "r1"},
                                        "runs": [{"run_id": "r1", "attempt": 1, "box_evidence": unboxed},
                                                 {"run_id": "r2", "attempt": 2, "box_evidence": boxed}]})
        self.assertEqual(text, "⚠ Kutusuz · run home paylaşılan")
        # Unknown values never reach the badge (no paths).
        text, _ = box_evidence_display({"runs": [{"attempt": 1, "box_evidence": {
            **boxed, "box_runtime": "/usr/bin/bwrap", "box_network": "/tmp/ns"}}]})
        self.assertEqual(text, "🔒 Kutulu · ? · ağ: ? · run home izole")

    def test_drawer_shows_box_evidence_and_clears_on_next_task(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            base = {"project": "inventory-proj", "status": "succeeded", "agent": "codex",
                    "attempt": 1, "created_at": "2026-11-23T12:00:00Z"}

            def load(detail):
                window._handle_task_detail_loaded(
                    (detail, {"content": ""}, "inventory-proj", detail["id"], window._task_request_id, "")
                )

            load({**base, "id": "task_boxed", "runs": [{"attempt": 1, "box_evidence": {
                "schema_version": 1, "box_mode": "required", "boxed": True, "box_runtime": "bwrap",
                "box_network": "slirp", "run_home_isolated": True}}]})
            self.assertEqual(window.lbl_box_evidence.text(), "🔒 Kutulu · bwrap · ağ: slirp · run home izole")
            load({**base, "id": "task_plain"})
            self.assertEqual(window.lbl_box_evidence.text(), BOX_EVIDENCE_NONE)
        finally:
            dispose_widget(window)
            if hasattr(window, "thread_pool") and window.thread_pool:
                window.thread_pool.waitForDone(1000)
            self.app.processEvents()

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.critical")
    def test_publish_dialog_handles_409_read_only_api_error_cleanly(self, mock_critical):
        self.mock_client.create_publish_proposal.side_effect = ApiError(
            409, "publish_not_applicable_read_only", {"detail": "publish_not_applicable_read_only"}
        )

        dialog = PublishDialog(self.mock_client, "inventory-proj", "task_ro")
        self.addCleanup(dispose_widget, dialog)
        dialog.confirm_checkbox.setChecked(True)
        dialog._run_preflight()

        self.assertIsNone(dialog.publish_id)
        self.assertFalse(dialog.preflight_passed)
        self.assertFalse(dialog.publish_btn.isEnabled())
        self.assertIn("publish_not_applicable_read_only", dialog.preflight_status.toPlainText())
        mock_critical.assert_called_once()
        self.assertIn("publish_not_applicable_read_only", mock_critical.call_args.args[2])

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.critical")
    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.information")
    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.question")
    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_publish_dialog_status_matrix_fail_closed(
        self, mock_warning, mock_question, mock_info, mock_critical
    ):
        from PySide6.QtWidgets import QMessageBox

        non_ready_payloads = [
            {"publish_id": "pub_s1", "status": "proposed", "preflight_result": {}},
            {"publish_id": "pub_s2", "status": "preflight_running", "preflight_result": {}},
            {"publish_id": "pub_s3", "status": "conflicted", "failure_reason": "publish_conflicted"},
            {"publish_id": "pub_s4", "status": "validation_failed", "failure_reason": "integration_validation_failed"},
            {"publish_id": "pub_s5", "status": "failed", "failure_reason": "publish_no_changes"},
            {"publish_id": "pub_s6", "status": "authorized", "preflight_result": {}},
            {"publish_id": "pub_s7", "status": "published", "preflight_result": {}},
            {"publish_id": "pub_s8", "status": "cancelled", "preflight_result": {}},
            {"publish_id": "pub_s9", "status": "unexpected_future_state", "preflight_result": {}},
            {"publish_id": "pub_s10", "status": None, "preflight_result": {}},
            {"publish_id": "pub_s11", "preflight_result": {}},
        ]
        for payload in non_ready_payloads:
            with self.subTest(status=payload.get("status", "<missing>")):
                mock_warning.reset_mock()
                self.mock_client.create_publish_proposal.return_value = {
                    "publish_id": payload["publish_id"],
                    "status": "proposed",
                }
                self.mock_client.preflight_publish.return_value = payload
                dialog = PublishDialog(self.mock_client, "inventory-proj", "task_1")
                try:
                    dialog.confirm_checkbox.setChecked(True)
                    dialog._run_preflight()
                    self.assertIsNone(dialog.publish_id)
                    self.assertFalse(dialog.preflight_passed)
                    self.assertFalse(dialog.publish_btn.isEnabled())
                    mock_warning.assert_called_once()
                    self.assertTrue(bool(mock_warning.call_args.args[2].strip()))
                finally:
                    dialog.close()
                    dialog.deleteLater()

        # _execute_publish must also fail closed when HTTP 200 returns status != "published"
        self.mock_client.create_publish_proposal.return_value = {
            "publish_id": "pub_exec_1",
            "status": "proposed",
        }
        self.mock_client.preflight_publish.return_value = {
            "publish_id": "pub_exec_1",
            "status": "ready",
            "preflight_result": {"changed_files": ["a.py"]},
        }
        self.mock_client.execute_publish.return_value = {
            "publish_id": "pub_exec_1",
            "status": "failed",
            "failure_reason": "target_head_moved",
        }
        mock_question.return_value = QMessageBox.Yes
        dialog = PublishDialog(self.mock_client, "inventory-proj", "task_1")
        try:
            dialog.confirm_checkbox.setChecked(True)
            dialog._run_preflight()
            self.assertTrue(dialog.publish_btn.isEnabled())
            dialog._execute_publish()
            mock_info.assert_not_called()
            mock_critical.assert_called_once()
            self.assertIn("target_head_moved", mock_critical.call_args.args[2])
            self.assertNotEqual(dialog.result(), PublishDialog.Accepted)
        finally:
            dialog.close()
            dialog.deleteLater()

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.critical")
    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.information")
    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.question")
    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_publish_dialog_real_backend_end_to_end_publish_and_read_only_409(
        self, mock_warning, mock_question, mock_info, mock_critical
    ):
        import json
        import subprocess
        import tempfile
        from pathlib import Path
        from fastapi.testclient import TestClient
        from PySide6.QtWidgets import QMessageBox

        from virtuoso.agents.capabilities import AgentTaskCapability
        from virtuoso.agents.registry import AgentDefinition, AgentRegistry
        from virtuoso.configuration import Settings
        from virtuoso.core.models import ExecutionResult
        from virtuoso.core.task_service import CoordinationService
        from virtuoso.core.validation import ValidationPipeline, ValidationProfile
        from virtuoso.storage.project_store import ProjectStore
        from virtuoso.vcs.publish import GitPublishManager
        from virtuoso.vcs.worktree import GitWorktreeManager
        from web_legacy_fixture import legacy_create_app

        def git(cwd: Path, *args: str) -> str:
            res = subprocess.run(
                ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
            )
            return res.stdout.strip()

        class DualAdapter:
            def __init__(self) -> None:
                self.mode = "mutate"

            def execute(self, task_path, project_path, *, control=None, execution_path=None):
                if self.mode == "mutate":
                    (Path(execution_path) / "feature.txt").write_text(
                        "published via dialog\n", encoding="utf-8"
                    )
                return ExecutionResult(True, "writer", 0, stdout="done")

        class HttpContractClient:
            def __init__(self, test_client: TestClient) -> None:
                self._tc = test_client

            def _check(self, response):
                if response.status_code >= 400:
                    payload = response.json() if response.content else {}
                    detail = payload.get("detail", response.text) if isinstance(payload, dict) else response.text
                    raise ApiError(response.status_code, str(detail), payload if isinstance(payload, dict) else None)
                return response.json()

            def create_publish_proposal(self, project: str, task_id: str, target_branch=None):
                data = {"target_branch": target_branch} if target_branch else {}
                return self._check(self._tc.post(f"/tasks/{project}/{task_id}/publishes", data=data))

            def preflight_publish(self, project: str, task_id: str, publish_id: str):
                return self._check(self._tc.post(f"/publishes/{project}/{task_id}/{publish_id}/preflight"))

            def execute_publish(self, project: str, task_id: str, publish_id: str):
                return self._check(self._tc.post(f"/publishes/{project}/{task_id}/{publish_id}/publish"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            project = ProjectStore.from_name(projects, "demo")
            (project.project_path / "file.txt").write_text("original\n", encoding="utf-8")
            git(project.project_path, "init", "-b", "master")
            git(project.project_path, "config", "user.name", "Virtuoso Test")
            git(project.project_path, "config", "user.email", "test@example.invalid")
            git(project.project_path, "add", "file.txt")
            git(project.project_path, "commit", "-m", "initial")
            head_before = git(project.project_path, "rev-parse", "HEAD")

            val_path = root / "validation.json"
            val_path.write_text(
                json.dumps(
                    {
                        "profiles": {
                            "default": {
                                "checks": [
                                    {
                                        "name": "pass",
                                        "command": [sys.executable, "-c", "print('ok')"],
                                        "timeout_seconds": 5,
                                        "required": True,
                                        "working_directory": "task_workspace",
                                    }
                                ]
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            worktrees = GitWorktreeManager(projects, projects / ".virtuoso" / "worktrees")
            publisher = GitPublishManager(projects, projects / ".virtuoso" / "integration")
            adapter = DualAdapter()
            definition = AgentDefinition(
                "writer",
                "tests.fakes:FakeAdapter",
                "Writer",
                True,
                "fake",
                5,
                capabilities=(
                    AgentTaskCapability.CODE_MODIFY,
                    AgentTaskCapability.RESEARCH_PERFORM,
                ),
            )
            registry = AgentRegistry([definition], default_agent="writer")
            registry.register_instance(definition, adapter)
            service = CoordinationService(
                repository_root=root,
                projects_root=projects,
                agent_registry=registry,
                workspace_mode="worktree",
                workspace_manager=worktrees,
                validation_pipeline=ValidationPipeline(
                    ValidationProfile.from_file(val_path), worktrees
                ),
                publish_vcs=publisher,
                integration_root=projects / ".virtuoso" / "integration",
                event_outbox_retry_seconds=0,
            )
            settings = Settings(
                repository_root=root,
                projects_root=projects,
                agent_config=root / "agents.json",
                plugin_root=root / "plugins",
            )
            tc = TestClient(legacy_create_app(settings=settings, service=service))
            contract_client = HttpContractClient(tc)

            # 1. End-to-end mutating task: proposal -> preflight (ready) -> execute (published)
            sub = service.submit_task("add feature.txt", project_name="demo")
            self.assertTrue(service.execute_task("demo", sub.task_id).success)
            ws = service.get_task("demo", sub.task_id).workspaces[-1]
            self.assertEqual(tc.post(f"/workspaces/demo/{ws.workspace_id}/snapshot").status_code, 200)
            self.assertEqual(tc.post(f"/tasks/demo/{sub.task_id}/accept").status_code, 200)

            mock_question.return_value = QMessageBox.Yes
            dialog = PublishDialog(contract_client, "demo", sub.task_id)  # type: ignore[arg-type]
            try:
                dialog.confirm_checkbox.setChecked(True)
                dialog._run_preflight()
                mock_warning.assert_not_called()
                mock_critical.assert_not_called()
                self.assertIsNotNone(dialog.publish_id)
                self.assertTrue(dialog.preflight_passed)
                self.assertTrue(dialog.publish_btn.isEnabled())
                self.assertIn("Durum: ready", dialog.preflight_status.toPlainText())

                dialog._execute_publish()
                mock_info.assert_called_once()
                self.assertIn("published", mock_info.call_args.args[2])
                self.assertEqual(dialog.result(), PublishDialog.Accepted)
            finally:
                dialog.close()
                dialog.deleteLater()

            head_after = git(project.project_path, "rev-parse", "HEAD")
            self.assertNotEqual(head_after, head_before)
            self.assertEqual(
                (project.project_path / "feature.txt").read_text(encoding="utf-8"),
                "published via dialog\n",
            )

            # 2. Read-only no-change task (#87): real 409 publish_not_applicable_read_only
            adapter.mode = "read_only"
            ro_sub = service.submit_task(
                "inspect repository without edits",
                project_name="demo",
                required_capabilities=("research.perform",),
            )
            self.assertTrue(service.execute_task("demo", ro_sub.task_id).success)
            ro_ws = service.get_task("demo", ro_sub.task_id).workspaces[-1]
            self.assertEqual(tc.post(f"/workspaces/demo/{ro_ws.workspace_id}/snapshot").status_code, 200)
            self.assertEqual(tc.post(f"/tasks/demo/{ro_sub.task_id}/accept").status_code, 200)

            mock_critical.reset_mock()
            ro_dialog = PublishDialog(contract_client, "demo", ro_sub.task_id)  # type: ignore[arg-type]
            try:
                ro_dialog.confirm_checkbox.setChecked(True)
                ro_dialog._run_preflight()
                self.assertIsNone(ro_dialog.publish_id)
                self.assertFalse(ro_dialog.preflight_passed)
                self.assertFalse(ro_dialog.publish_btn.isEnabled())
                mock_critical.assert_called_once()
                self.assertIn("publish_not_applicable_read_only", mock_critical.call_args.args[2])
            finally:
                ro_dialog.close()
                ro_dialog.deleteLater()


if __name__ == "__main__":
    unittest.main()
