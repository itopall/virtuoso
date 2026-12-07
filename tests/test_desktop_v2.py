"""Unit tests for Virtuoso Desktop V2 Modern Studio Shell components."""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import env_guards  # noqa: E402
from qt_cleanup import dispose_widget  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog

from virtuoso.ui.desktop.api_client import ApiError, DesktopApiClient
from virtuoso.ui.desktop.dashboard_view import DashboardView
from virtuoso.ui.desktop.dialogs import CreateTaskDialog
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow
from virtuoso.ui.desktop.settings_view import SettingsView
from virtuoso.ui.desktop.web_preview import WebPreviewWidget


class TestDesktopV2(unittest.TestCase):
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
        self.mock_client.health.return_value = {
            "status": "ok",
            "service": "virtuoso-daemon",
            "principal": "operator:local",
        }
        self.mock_client.list_projects.return_value = ["inventory-proj", "billing-service"]
        self.mock_client.list_tasks.return_value = [
            {
                "state": {
                    "id": "task_1",
                    "project": "inventory-proj",
                    "status": "review_pending",
                    "agent": "codex",
                    "attempt": 1,
                    "created_at": "2026-11-15T12:00:00Z",
                }
            },
            {
                "state": {
                    "id": "task_2",
                    "project": "inventory-proj",
                    "status": "succeeded",
                    "agent": "claude",
                    "attempt": 1,
                    "created_at": "2026-11-15T12:05:00Z",
                }
            },
            {
                "state": {
                    "id": "task_3",
                    "project": "billing-service",
                    "status": "running",
                    "agent": "antigravity",
                    "attempt": 2,
                    "created_at": "2026-11-15T12:10:00Z",
                }
            },
        ]
        self.mock_client.get_supervisor.return_value = {
            "state": "active",
            "pid": 42000,
            "active_task_id": "task_3",
            "lease_expires_at": "2026-11-15T13:00:00Z",
        }
        self.mock_client.get_outbox.return_value = {
            "health": {"pending_events": 0, "failed_deliveries": 0},
            "events": [],
        }

    def tearDown(self):
        self.app.processEvents()

    def test_sidebar_navigation_switches_views(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            self.assertIsNotNone(window.dashboard_view)
            self.assertIsNotNone(window.projects_view)
            self.assertIsNotNone(window.settings_view)

            # Switch to Dashboard
            window.btn_side_dashboard.click()
            self.assertEqual(window.main_stack.currentIndex(), 0)

            # Switch to Projects
            window.btn_side_projects.click()
            self.assertEqual(window.main_stack.currentIndex(), 1)

            # Switch to Workflows (DAG tab in projects)
            window.btn_side_workflows.click()
            self.assertEqual(window.main_stack.currentIndex(), 1)
            self.assertEqual(window.center_tabs.currentIndex(), 0)

            # Switch to Agents (Sessions tab in projects)
            window.btn_side_agents.click()
            self.assertEqual(window.main_stack.currentIndex(), 1)
            self.assertEqual(window.center_tabs.currentIndex(), 1)

            # Switch to Reviews (PR review tab in projects)
            window.btn_side_reviews.click()
            self.assertEqual(window.main_stack.currentIndex(), 1)
            self.assertEqual(window.center_tabs.currentIndex(), 3)

            # Switch to Settings
            window.btn_side_settings.click()
            self.assertEqual(window.main_stack.currentIndex(), 2)
        finally:
            dispose_widget(window)

    def test_dashboard_metrics_and_recent_tasks(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        try:
            window._handle_fetch_success(
                (
                    self.mock_client.health.return_value,
                    ["inventory-proj", "billing-service"],
                    self.mock_client.list_tasks.return_value,
                    {},
                    None,
                    None,
                    {},
                    window._refresh_generation,
                    None,
                    None,
                    None,
                    self.mock_client.get_supervisor.return_value,
                    self.mock_client.get_outbox.return_value,
                ),
                silent=True,
            )

            # Verify Dashboard Stat Cards
            self.assertEqual(window.dashboard_view.card_projects.lbl_value.text(), "2")
            self.assertEqual(window.dashboard_view.card_tasks.lbl_value.text(), "3")
            self.assertEqual(window.dashboard_view.card_pending_reviews.lbl_value.text(), "1")
            self.assertEqual(window.dashboard_view.card_running.lbl_value.text(), "1")
            self.assertEqual(window.dashboard_view.card_succeeded.lbl_value.text(), "1")
            self.assertEqual(window.dashboard_view.card_supervisor.lbl_value.text(), "ACTIVE")

            # Verify Recent tasks table
            self.assertEqual(window.dashboard_view.tasks_table.rowCount(), 3)
            self.assertEqual(window.dashboard_view.tasks_table.item(0, 1).text(), "task_1")
            self.assertEqual(window.dashboard_view.tasks_table.item(1, 1).text(), "task_2")
            self.assertEqual(window.dashboard_view.tasks_table.item(2, 1).text(), "task_3")
        finally:
            dispose_widget(window)

    def test_dashboard_supervisor_card_never_reports_active_without_data(self):
        # A failed or empty /supervisor response must read as unknown, not as a healthy daemon.
        view = DashboardView()
        try:
            for missing in (None, {}):
                view.update_data(projects=[], tasks=[], supervisor=missing)
                self.assertEqual(view.card_supervisor.lbl_value.text(), "BİLİNMİYOR")
                self.assertNotIn("Online", view.card_supervisor.lbl_subtitle.text())
                self.assertNotIn("#10b981", view.lbl_system_info.text())

            view.update_data(projects=[], tasks=[], supervisor={"state": "offline"})
            self.assertEqual(view.card_supervisor.lbl_value.text(), "OFFLINE")
            self.assertNotIn("#10b981", view.lbl_system_info.text())

            view.update_data(projects=[], tasks=[], supervisor={"state": "active", "pid": 7})
            self.assertEqual(view.card_supervisor.lbl_value.text(), "ACTIVE")
            self.assertIn("#10b981", view.lbl_system_info.text())
        finally:
            view.close()
            view.deleteLater()

    def test_create_task_dialog_validation_and_submission(self):
        self.mock_client.submit_task.return_value = {
            "status": "queued",
            "project": "inventory-proj",
            "task_id": "task_new_99",
        }

        dialog = CreateTaskDialog(
            api_client=self.mock_client,
            projects=["inventory-proj", "billing-service"],
            default_project="inventory-proj",
        )

        # Empty description should show warning and not submit
        dialog.desc_input.setPlainText("   ")
        with patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning") as mock_warn:
            dialog._validate_and_submit()
            mock_warn.assert_called_once()
            self.assertIsNone(dialog.created_task)

        # Valid description
        dialog.desc_input.setPlainText("Implement new stock audit algorithm")
        dialog.agent_combo.setCurrentIndex(1)  # codex
        dialog.req_caps_input.setText("code.modify")

        with patch("virtuoso.ui.desktop.dialogs.QMessageBox.information") as mock_info:
            dialog._validate_and_submit()
            mock_info.assert_called_once()
            self.assertEqual(dialog.result(), QDialog.Accepted)
            self.assertEqual(dialog.created_task["task_id"], "task_new_99")
            self.mock_client.submit_task.assert_called_once_with(
                description="Implement new stock audit algorithm",
                project="inventory-proj",
                agent="codex",
                required_capabilities="code.modify",
                preferred_capabilities="",
                excluded_agents="",
            )

    def test_create_task_dialog_agent_keys_match_registry(self):
        # The daemon resolves agents by registry key; "claude" was refused (400).
        import json
        from pathlib import Path

        config = json.loads((Path(__file__).resolve().parents[1] / "config" / "agents.json").read_text())
        agents = config.get("agents", config)
        registry = {
            item["name"] if isinstance(item, dict) else item
            for item in (agents if isinstance(agents, list) else agents.keys())
        }
        dialog = CreateTaskDialog(api_client=self.mock_client, projects=["p"])
        try:
            offered = {dialog.agent_combo.itemData(i) for i in range(dialog.agent_combo.count())}
            self.assertEqual(offered - {"auto"}, registry)
            self.assertEqual(set(dialog.excluded_checks), registry)
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_create_task_dialog_sends_a_typed_name_as_new_project(self):
        # #179: a typed name that is not a listed project names a new project.
        self.mock_client.submit_task.return_value = {"project": "yeni-proje", "task_id": "t1"}
        dialog = CreateTaskDialog(api_client=self.mock_client, projects=["p"])
        try:
            dialog.desc_input.setPlainText("Dosya ekle")
            dialog.project_combo.setEditText("yeni-proje")
            with patch("virtuoso.ui.desktop.dialogs.QMessageBox.information"):
                dialog._validate_and_submit()
            kwargs = self.mock_client.submit_task.call_args.kwargs
            self.assertIsNone(kwargs["project"])
            self.assertEqual(kwargs["new_project"], "yeni-proje")

            # Picking a listed project still sends it as the selected project.
            self.mock_client.submit_task.reset_mock()
            dialog.project_combo.setCurrentIndex(dialog.project_combo.findData("p"))
            with patch("virtuoso.ui.desktop.dialogs.QMessageBox.information"):
                dialog._validate_and_submit()
            kwargs = self.mock_client.submit_task.call_args.kwargs
            self.assertEqual(kwargs["project"], "p")
            self.assertNotIn("new_project", kwargs)
        finally:
            dispose_widget(dialog)

    def test_create_task_dialog_excluded_agents_and_read_only_preset(self):
        self.mock_client.submit_task.return_value = {"project": "p", "task_id": "task_ro"}
        dialog = CreateTaskDialog(api_client=self.mock_client, projects=["p"], default_project="p")
        try:
            dialog.desc_input.setPlainText("Depo yapısını analiz et")
            # The chosen agent cannot also be excluded.
            dialog.excluded_checks["codex"].setChecked(True)
            dialog.agent_combo.setCurrentIndex(dialog.agent_combo.findData("codex"))
            self.assertFalse(dialog.excluded_checks["codex"].isEnabled())
            self.assertFalse(dialog.excluded_checks["codex"].isChecked())
            dialog.agent_combo.setCurrentIndex(dialog.agent_combo.findData("auto"))
            self.assertTrue(dialog.excluded_checks["codex"].isEnabled())

            # Excluding every agent leaves automatic routing nothing to pick.
            for box in dialog.excluded_checks.values():
                box.setChecked(True)
            with patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning") as mock_warn:
                dialog._validate_and_submit()
            mock_warn.assert_called_once()
            self.mock_client.submit_task.assert_not_called()
            dialog.excluded_checks["codex"].setChecked(False)

            # Read-only preset replaces the required capabilities and restores them after.
            dialog.req_caps_input.setText("code.modify")
            dialog.read_only_check.setChecked(True)
            self.assertEqual(dialog.req_caps_input.text(), "research.perform")
            self.assertTrue(dialog.req_caps_input.isReadOnly())
            dialog.read_only_check.setChecked(False)
            self.assertEqual(dialog.req_caps_input.text(), "code.modify")
            self.assertFalse(dialog.req_caps_input.isReadOnly())
            dialog.read_only_check.setChecked(True)

            with patch("virtuoso.ui.desktop.dialogs.QMessageBox.information"):
                dialog._validate_and_submit()
            self.mock_client.submit_task.assert_called_once_with(
                description="Depo yapısını analiz et",
                project="p",
                agent="auto",
                required_capabilities="research.perform",
                preferred_capabilities="",
                excluded_agents="claude-code,antigravity",
            )
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_create_task_dialog_attachment_is_chosen_sent_and_refused(self):
        import tempfile
        from pathlib import Path

        self.mock_client.submit_task.return_value = {"project": "p", "task_id": "task_att"}
        dialog = CreateTaskDialog(api_client=self.mock_client, projects=["p"], default_project="p")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                image = Path(tmp) / "<b>ekran.png"
                image.write_bytes(b"x" * 2048)
                self.assertEqual(dialog.attachment_label.textFormat(), Qt.PlainText)
                self.assertFalse(dialog.clear_attachment_btn.isEnabled())

                # Cancelling the file picker keeps no attachment.
                with patch("virtuoso.ui.desktop.dialogs.QFileDialog.getOpenFileName", return_value=("", "")):
                    dialog.attach_btn.click()
                self.assertIsNone(dialog.attachment_path)
                with patch("virtuoso.ui.desktop.dialogs.QFileDialog.getOpenFileName", return_value=(str(image), "")):
                    dialog.attach_btn.click()
                self.assertEqual(dialog.attachment_path, str(image))
                self.assertIn("<b>ekran.png (2.0 KiB)", dialog.attachment_label.text())
                self.assertTrue(dialog.clear_attachment_btn.isEnabled())

                # Directories, missing and oversize files are refused before sending.
                with patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning") as mock_warn:
                    self.assertFalse(dialog.set_attachment(tmp))
                    self.assertFalse(dialog.set_attachment(str(Path(tmp) / "yok.png")))
                    with patch("virtuoso.ui.desktop.dialogs.ATTACHMENT_READ_LIMIT_BYTES", 1024):
                        self.assertFalse(dialog.set_attachment(str(image)))
                self.assertEqual(mock_warn.call_count, 3)
                self.assertEqual(dialog.attachment_path, str(image))

                dialog.desc_input.setPlainText("Ekteki görseli incele")
                with patch("virtuoso.ui.desktop.dialogs.QMessageBox.information"):
                    dialog._validate_and_submit()
                self.mock_client.submit_task.assert_called_once_with(
                    description="Ekteki görseli incele",
                    project="p",
                    agent="auto",
                    required_capabilities="",
                    preferred_capabilities="",
                    excluded_agents="",
                    attachment_path=str(image),
                )
                dialog.clear_attachment_btn.click()
                self.assertIsNone(dialog.attachment_path)
                self.assertEqual(dialog.attachment_label.text(), "Ek yok")
        finally:
            dispose_widget(dialog)

    def test_create_task_dialog_explains_daemon_upload_limit_and_redacts(self):
        secret = "ghp_" + "K" * 36
        dialog = CreateTaskDialog(api_client=self.mock_client, projects=["p"], default_project="p")
        try:
            dialog.desc_input.setPlainText("Ekle")
            for error, expected in (
                (ApiError(413, "Dosya boyutu limiti aşıldı"), "yükleme sınırını aşıyor"),
                (ApiError(400, f"bad token {secret}"), "bad token"),
            ):
                self.mock_client.submit_task.side_effect = error
                with patch("virtuoso.ui.desktop.dialogs.QMessageBox.critical") as mock_critical:
                    dialog._validate_and_submit()
                shown = mock_critical.call_args.args[2]
                self.assertIn(expected, shown)
                self.assertNotIn(secret, shown)
                self.assertIsNone(dialog.created_task)
        finally:
            dispose_widget(dialog)

    def test_create_task_dialog_shows_daemon_refusal_reason(self):
        # Issue #44: the daemon refuses a project that is not a Git repository;
        # the dialog shows that reason, not the raw HTTP wrapper.
        reason = "'plain' projesi bir Git deposu değil; görev oluşturulmadı."
        self.mock_client.submit_task.side_effect = ApiError(400, reason)
        dialog = CreateTaskDialog(
            api_client=self.mock_client,
            projects=["plain"],
            default_project="plain",
        )
        dialog.desc_input.setPlainText("Add a file")

        with patch("virtuoso.ui.desktop.dialogs.QMessageBox.critical") as mock_critical:
            dialog._validate_and_submit()

        mock_critical.assert_called_once()
        shown = mock_critical.call_args.args[2]
        self.assertIn(reason, shown)
        self.assertNotIn("API error (400)", shown)
        self.assertIsNone(dialog.created_task)
        self.assertTrue(dialog.submit_btn.isEnabled())

    def test_settings_view_ping_and_interval(self):
        settings_view = SettingsView(self.mock_client, refresh_interval_ms=5000)
        try:
            settings_view.update_diagnostics(
                health=self.mock_client.health.return_value,
                supervisor=self.mock_client.get_supervisor.return_value,
                outbox=self.mock_client.get_outbox.return_value,
            )

            diag_text = settings_view.lbl_diagnostics.text()
            self.assertIn("VIRTUOSO STUDIO V2", diag_text)
            self.assertIn("operator:local", diag_text)
            self.assertIn("Supervisor PID: 42000", diag_text)

            # Test ping
            settings_view._test_connection()
            self.assertIn("Başarılı", settings_view.lbl_ping_result.text())
        finally:
            settings_view.deleteLater()

    def test_settings_view_scrolls_instead_of_squeezing_rows(self):
        """#221: on a 768 px screen the rows kept their height and the page scrolls."""
        settings_view = SettingsView(self.mock_client, refresh_interval_ms=5000)
        try:
            settings_view.resize(1150, 600)
            settings_view.show()
            QApplication.processEvents()
            self.assertGreater(settings_view.scroll_area.verticalScrollBar().maximum(), 0)
            for widget in (
                settings_view.server_url_input,
                settings_view.btn_test_conn,
                settings_view.lbl_policy_baseline,
                settings_view.lbl_release_version,
            ):
                self.assertGreaterEqual(widget.height(), widget.minimumSizeHint().height())
        finally:
            settings_view.close()
            settings_view.deleteLater()

    def test_web_preview_widget_fallback(self):
        """Verify fallback HTML renderer is safely selected in headless CI / offscreen mode."""
        preview = WebPreviewWidget()
        try:
            self.assertIsNotNone(preview.lbl_engine_badge)
            self.assertIn("HTML Renderer", preview.lbl_engine_badge.text())
            preview.load_url("http://127.0.0.1:8000/tasks/p/t/live")
            self.assertEqual(preview.current_url, "http://127.0.0.1:8000/tasks/p/t/live")
        finally:
            preview.close()
            preview.deleteLater()

    @unittest.skipIf(
        os.environ.get("QT_QPA_PLATFORM") == "offscreen"
        or (not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY")),
        "Real X11/Wayland display required for native Qt WebEngine tests",
    )
    def test_web_preview_widget_x11_engine(self):
        """Verify native Qt WebEngine is utilized when running in a real X11/Wayland environment."""
        preview = WebPreviewWidget(enable_web_engine=True)
        try:
            self.assertIsNotNone(preview.lbl_engine_badge)
            preview.load_url("http://127.0.0.1:8000/tasks/p/t/live")
            self.assertEqual(preview.current_url, "http://127.0.0.1:8000/tasks/p/t/live")
        finally:
            preview.close()
            preview.deleteLater()


if __name__ == "__main__":
    unittest.main()
