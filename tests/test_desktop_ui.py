"""Headless UI tests for Virtuoso Desktop PySide6 components."""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

# Force offscreen Qt platform plugin before PySide6 loads
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import env_guards  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtWidgets import QApplication

from virtuoso.ui.desktop.api_client import ApiError, DesktopApiClient
from virtuoso.ui.desktop.dialogs import PublishDialog, ReworkDialog
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow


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
            window.close()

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
            window.close()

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
            window.close()

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_rework_dialog_validation(self, mock_msg_warning):
        dialog = ReworkDialog("task_1")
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
        self.mock_client.create_publish_proposal.return_value = {"publish_id": "pub_101"}
        self.mock_client.preflight_publish.return_value = {
            "status": "preflighted",
            "preflight_passed": True,
            "preflight_details": {"mergeable": True},
        }

        dialog = PublishDialog(self.mock_client, "inventory-proj", "task_1")

        # Before preflight and without checkbox, Publish button MUST be disabled
        self.assertFalse(dialog.publish_btn.isEnabled())

        # Checkbox checked but no preflight yet -> still disabled
        dialog.confirm_checkbox.setChecked(True)
        self.assertFalse(dialog.publish_btn.isEnabled())

        # Run preflight
        dialog._run_preflight()
        self.assertEqual(dialog.publish_id, "pub_101")
        self.assertIn("EVET", dialog.preflight_status.toPlainText())

        # Now that preflight passed and checkbox is checked, Publish button is enabled
        self.assertTrue(dialog.publish_btn.isEnabled())

        # Uncheck checkbox -> button becomes disabled again
        dialog.confirm_checkbox.setChecked(False)
        self.assertFalse(dialog.publish_btn.isEnabled())

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_publish_dialog_preflight_failure_negative(self, mock_warning):
        self.mock_client.create_publish_proposal.return_value = {"publish_id": "pub_fail_1"}
        self.mock_client.preflight_publish.return_value = {
            "status": "conflict",
            "preflight_passed": False,
            "preflight_details": {"mergeable": False, "conflicts": ["file1.py"]},
        }

        dialog = PublishDialog(self.mock_client, "inventory-proj", "task_1")
        dialog.confirm_checkbox.setChecked(True)
        dialog._run_preflight()

        # Invariant: publish_id and preflight_passed MUST be cleared
        self.assertIsNone(dialog.publish_id)
        self.assertFalse(dialog.preflight_passed)
        # Publish button MUST remain disabled even when checkbox is checked
        self.assertFalse(dialog.publish_btn.isEnabled())
        mock_warning.assert_called_once()

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.critical")
    def test_publish_dialog_preflight_exception_negative(self, mock_critical):
        self.mock_client.create_publish_proposal.return_value = {"publish_id": "pub_err_1"}
        self.mock_client.preflight_publish.side_effect = RuntimeError("Daemon network drop")

        dialog = PublishDialog(self.mock_client, "inventory-proj", "task_1")
        dialog.confirm_checkbox.setChecked(True)
        dialog._run_preflight()

        self.assertIsNone(dialog.publish_id)
        self.assertFalse(dialog.preflight_passed)
        self.assertFalse(dialog.publish_btn.isEnabled())
        mock_critical.assert_called_once()

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning")
    def test_publish_dialog_target_branch_change_invalidates(self, mock_warning):
        self.mock_client.create_publish_proposal.return_value = {"publish_id": "pub_ok_1"}
        self.mock_client.preflight_publish.return_value = {
            "status": "preflighted",
            "preflight_passed": True,
            "preflight_details": {"mergeable": True},
        }

        dialog = PublishDialog(self.mock_client, "inventory-proj", "task_1")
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
            window.close()
            if hasattr(window, "thread_pool") and window.thread_pool:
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
            window.close()
            if hasattr(window, "thread_pool") and window.thread_pool:
                window.thread_pool.waitForDone(1000)
            self.app.processEvents()

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.critical")
    def test_publish_dialog_handles_409_read_only_api_error_cleanly(self, mock_critical):
        self.mock_client.create_publish_proposal.side_effect = ApiError(
            409, "publish_not_applicable_read_only", {"detail": "publish_not_applicable_read_only"}
        )

        dialog = PublishDialog(self.mock_client, "inventory-proj", "task_ro")
        dialog.confirm_checkbox.setChecked(True)
        dialog._run_preflight()

        self.assertIsNone(dialog.publish_id)
        self.assertFalse(dialog.preflight_passed)
        self.assertFalse(dialog.publish_btn.isEnabled())
        self.assertIn("publish_not_applicable_read_only", dialog.preflight_status.toPlainText())
        mock_critical.assert_called_once()
        self.assertIn("publish_not_applicable_read_only", mock_critical.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
