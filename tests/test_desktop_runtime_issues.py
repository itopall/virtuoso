"""Desktop runtime issues view and resolve (#88 P2-3).

The daemon is a ``MagicMock(spec=DesktopApiClient)`` or a real
CoordinationService over a temporary runtime directory.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import env_guards  # noqa: E402
from qt_cleanup import dispose_widget  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from virtuoso.gateways.web import RUNTIME_ISSUE_LIMIT, _runtime_issues_view  # noqa: E402
from virtuoso.ui.desktop.api_client import (  # noqa: E402
    ISSUE_RESOLVE_REASON_MAX_CHARS,
    ApiError,
    DesktopApiClient,
)
from virtuoso.ui.desktop.dialogs import (  # noqa: E402
    IssueResolveDialog,
    IssuesDialog,
    runtime_issue_text,
)
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow  # noqa: E402

SECRET = "ghp_" + "Q" * 36


def raw(issue_id="issue_1", *, record_type="task", resolved=False, last="2026-12-02T00:00:00"):
    item = {
        "issue_id": issue_id, "key": "k", "project": "demo", "path": f"/p/{SECRET}.json",
        "record_type": record_type, "error": f"bad json {SECRET}",
        "first_seen_at": "2026-12-01T00:00:00", "last_seen_at": last,
    }
    if resolved:
        item.update(resolved_at="2026-12-03T00:00:00", resolved_by="operator:local",
                    resolution_reason=f"fixed {SECRET}")
    return item


def view(*items, can_resolve=True):
    return _runtime_issues_view(list(items) or [raw()], can_resolve=can_resolve)


class RuntimeIssuesViewTests(unittest.TestCase):
    def test_view_is_redacted_and_flagged(self):
        result = _runtime_issues_view([
            raw(), raw("issue_2", resolved=True), raw("issue_3", record_type="artifact_manifest"),
            raw("outbox:e1", record_type="event_delivery"), "not-a-dict",
        ], can_resolve=True)
        self.assertNotIn(SECRET, repr(result))
        self.assertNotIn("key", result["issues"][0])
        self.assertEqual((result["count"], result["open_count"], result["can_resolve"]), (4, 3, True))
        self.assertEqual([i["can_resolve"] for i in result["issues"]], [True, False, False, False])
        self.assertTrue(result["issues"][1]["resolved"])
        self.assertIn("[REDACTED]", result["issues"][1]["resolution_reason"])
        denied = _runtime_issues_view([raw()], can_resolve=False)
        self.assertFalse(denied["issues"][0]["can_resolve"])
        many = _runtime_issues_view([raw(f"i{n}") for n in range(RUNTIME_ISSUE_LIMIT + 3)], can_resolve=False)
        self.assertEqual((len(many["issues"]), many["count"]), (RUNTIME_ISSUE_LIMIT, RUNTIME_ISSUE_LIMIT + 3))
        self.assertEqual(_runtime_issues_view(None, can_resolve=False)["issues"], [])

    def test_route_with_a_real_coordination_service(self):
        from fastapi.testclient import TestClient
        from web_legacy_fixture import legacy_create_app

        from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
        from virtuoso.configuration import Settings
        from virtuoso.core.authorization import (
            AuthorizationDenied, AuthorizationService, Capability, Principal,
            PrincipalSource, PrincipalType,
        )
        from virtuoso.core.task_service import CoordinationService
        from virtuoso.storage.authorization_policy import bootstrap_authorization_policy
        from virtuoso.storage.project_store import ProjectStore

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            projects = root / "projects"
            ProjectStore.from_name(projects, "demo").initialize()
            coord = CoordinationService(
                repository_root=root, projects_root=projects,
                agent_registry=AgentRegistry.from_file(default_agent_config_path()),
                authorization=AuthorizationService(bootstrap_authorization_policy(
                    web_principal_id="operator:local", telegram_user_id=0)),
            )
            settings = Settings(
                repository_root=root, projects_root=projects,
                agent_config=default_agent_config_path(), plugin_root=root / "plugins",
                web_principal="operator:local",
            )
            stored = coord.runtime.record_issue(
                project="demo", path=f"/p/{SECRET}.json", record_type="task", error=f"broken {SECRET}",
            )
            client = TestClient(legacy_create_app(settings=settings, service=coord))
            response = client.get("/issues.json")
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertNotIn(SECRET, response.text)
            self.assertEqual(body["issues"][0]["issue_id"], stored["issue_id"])
            # An open, stored issue follows the principal's resolve right.
            self.assertEqual(body["issues"][0]["can_resolve"], body["can_resolve"])
            with patch.object(coord, "can", return_value=True):
                granted = client.get("/issues.json").json()
            self.assertTrue(granted["issues"][0]["can_resolve"])
            # The desktop resolve goes through the existing form route.
            with patch.object(coord, "can", return_value=True), \
                    patch.object(coord, "require_capability", return_value=None):
                resolved = client.post(f"/issues/{stored['issue_id']}/resolve", data={"reason": "fixed"})
            self.assertEqual(resolved.status_code, 200, resolved.text)
            after = client.get("/issues.json").json()
            self.assertEqual((after["open_count"], after["issues"][0]["resolved"]), (0, True))
            stranger = Principal("operator:stranger", PrincipalType.OPERATOR, "S", PrincipalSource.WEB, True)
            try:
                coord.authorization.require(stranger, Capability.ISSUES_READ, None)
            except AuthorizationDenied as error:
                denial = error
            with patch.object(coord, "require_capability", side_effect=denial):
                self.assertEqual(client.get("/issues.json").status_code, 403)


class RuntimeIssuesClientTests(unittest.TestCase):
    @patch.object(DesktopApiClient, "request")
    def test_calls_map_to_daemon_routes(self, mock_request):
        client = DesktopApiClient()
        mock_request.return_value = {"issues": []}
        self.assertEqual(client.get_runtime_issues(), {"issues": []})
        mock_request.assert_called_with("GET", "/issues.json")
        client.resolve_runtime_issue("issue/1", "  fixed  ")
        mock_request.assert_called_with("POST", "/issues/issue%2F1/resolve", data={"reason": "fixed"})
        mock_request.reset_mock()
        for issue_id, reason in (("", "x"), ("i", "  "), ("i", "x" * (ISSUE_RESOLVE_REASON_MAX_CHARS + 1))):
            with self.assertRaises(ValueError):
                client.resolve_runtime_issue(issue_id, reason)
        mock_request.assert_not_called()
        mock_request.return_value = "odd"
        self.assertEqual(client.get_runtime_issues(), {})
        self.assertEqual(client.resolve_runtime_issue("i", "x"), {})


class RuntimeIssueTextTests(unittest.TestCase):
    def test_text_covers_resolution_and_hints(self):
        resolved = view(raw(resolved=True))["issues"][0]
        text = runtime_issue_text(resolved)
        self.assertIn("Çözüldü: 2026-12-03", text)
        self.assertIn("Gerekçe:", text)
        artifact = runtime_issue_text({"record_type": "artifact_manifest"})
        self.assertIn("/issues/artifacts", artifact)
        outbox = runtime_issue_text({"record_type": "event_delivery"})
        self.assertIn("Outbox", outbox)
        self.assertIn("Sorun: -", runtime_issue_text("not-a-dict"))


class RuntimeIssueDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def dialog(self, state):
        dialog = IssuesDialog(state)
        self.addCleanup(dispose_widget, dialog)
        emitted = []
        dialog.resolve_requested.connect(lambda issue_id, reason: emitted.append((issue_id, reason)))
        dialog.refresh_requested.connect(lambda: emitted.append(("refresh", "")))
        return dialog, emitted

    def test_open_issues_first_and_resolve_flag(self):
        state = view(raw("a", last="2026-12-02"), raw("b", resolved=True),
                     raw("c", record_type="artifact_x"))
        dialog, emitted = self.dialog(state)
        self.assertEqual(dialog.table.rowCount(), 2)
        self.assertEqual(dialog.selected_issue_id(), "a")
        self.assertTrue(dialog.btn_resolve.isEnabled())
        self.assertIn("Toplam: 3 · açık: 2", dialog.lbl_summary.text())
        self.assertIn("Sorun: a", dialog.details.toPlainText())
        dialog.table.selectRow(1)
        self.assertEqual(dialog.selected_issue_id(), "c")
        self.assertFalse(dialog.btn_resolve.isEnabled())
        dialog.show_resolved.setChecked(True)
        self.assertEqual(dialog.table.rowCount(), 3)
        self.assertEqual(dialog.selected_issue_id(), "c")
        dialog.btn_refresh.click()
        self.assertEqual(emitted, [("refresh", "")])
        dialog.set_busy(True)
        self.assertFalse(dialog.btn_refresh.isEnabled())
        dialog._on_refresh_clicked()
        dialog._on_resolve_clicked()
        self.assertEqual(len(emitted), 1)

    def test_empty_truncated_and_denied_states(self):
        state = view(raw(resolved=True), can_resolve=False)
        state["count"] = 9
        dialog, _ = self.dialog(state)
        self.assertEqual(dialog.table.rowCount(), 0)
        self.assertIn("Açık çalışma zamanı sorunu yok", dialog.details.toPlainText())
        self.assertIn("en yeni 1 kayıt", dialog.lbl_summary.text())
        self.assertIn("çözme yetkiniz yok", dialog.lbl_summary.text())
        self.assertIn("quarantine.acknowledge", dialog.btn_resolve.toolTip())
        dialog.show_resolved.setChecked(True)
        dialog.set_state({"issues": []})
        self.assertIn("Gösterilecek kayıt yok", dialog.details.toPlainText())
        dialog.set_state("not-a-dict")
        self.assertFalse(dialog.btn_resolve.isEnabled())

    @patch("virtuoso.ui.desktop.dialogs.IssueResolveDialog")
    def test_resolve_needs_a_reason_dialog(self, mock_resolve):
        dialog, emitted = self.dialog(view())
        mock_resolve.return_value.exec.return_value = QDialog.Rejected
        mock_resolve.return_value.get_reason.return_value = "fixed"
        dialog.btn_resolve.click()
        self.assertEqual(emitted, [])
        mock_resolve.return_value.deleteLater.assert_called()
        mock_resolve.return_value.exec.return_value = QDialog.Accepted
        dialog.btn_resolve.click()
        self.assertEqual(emitted, [("issue_1", "fixed")])

    def test_reason_dialog_requires_text(self):
        dialog = IssueResolveDialog(view()["issues"][0])
        self.addCleanup(dispose_widget, dialog)
        self.assertFalse(dialog.btn_resolve.isEnabled())
        dialog._on_accept()
        self.assertEqual(dialog.result(), 0)
        dialog.reason_text.setPlainText("x" * (ISSUE_RESOLVE_REASON_MAX_CHARS + 1))
        self.assertFalse(dialog.btn_resolve.isEnabled())
        dialog.reason_text.setPlainText("  stale record removed  ")
        self.assertTrue(dialog.btn_resolve.isEnabled())
        self.assertEqual(dialog.get_reason(), "stale record removed")
        dialog._on_accept()
        self.assertEqual(dialog.result(), QDialog.Accepted)


class RuntimeIssueMainWindowTests(unittest.TestCase):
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

    def drain(self):
        for _ in range(3):
            self.window.thread_pool.waitForDone(5000)
            self.app.processEvents()

    @patch("virtuoso.ui.desktop.main_window.IssuesDialog")
    def test_dashboard_button_opens_dialog(self, mock_dialog):
        state = view()
        self.client.get_runtime_issues.return_value = state
        self.window.dashboard_view.btn_runtime_issues.click()
        self.drain()
        self.assertEqual(mock_dialog.call_args[0][0], state)
        mock_dialog.return_value.exec.assert_called_once()
        self.assertIsNone(self.window._issues_dialog)
        self.assertTrue(self.window.dashboard_view.btn_runtime_issues.isEnabled())
        # An already open dialog blocks a second one.
        self.window._issues_dialog = MagicMock()
        self.window._open_runtime_issues()
        self.window._on_runtime_issues_for_dialog(state)
        self.drain()
        self.assertEqual(mock_dialog.call_count, 1)

    def test_resolve_and_refresh_reload_the_list(self):
        window = self.window
        dialog = MagicMock()
        window._issues_dialog = dialog
        state = view()
        self.client.get_runtime_issues.return_value = state
        messages = []
        window.status_bar.showMessage = lambda text, *args: messages.append(text)
        window._run_runtime_issue_step(dialog, "issue_1", "fixed")
        self.drain()
        window._run_runtime_issue_step(dialog, "", "")
        self.drain()
        self.client.resolve_runtime_issue.assert_called_once_with("issue_1", "fixed")
        self.assertEqual(self.client.get_runtime_issues.call_count, 2)
        dialog.set_busy.assert_called_with(False)
        dialog.set_state.assert_called_with(state)
        self.assertEqual(messages, ["Sorun çözüldü olarak işaretlendi."])
        # Stale or foreign dialog: nothing runs, nothing is shown.
        other = MagicMock()
        window._run_runtime_issue_step(other, "issue_1", "x")
        window._issues_dialog = None
        window._on_runtime_issue_step_done(dialog, "", state)
        self.drain()
        self.client.resolve_runtime_issue.assert_called_once()
        self.assertEqual(dialog.set_state.call_count, 2)
        window._issues_dialog = dialog
        window._on_runtime_issue_step_done(dialog, "", "odd")
        dialog.set_state.assert_called_with({})

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    def test_failures_are_redacted(self, mock_critical):
        window = self.window
        dialog = MagicMock()
        window._issues_dialog = dialog
        self.client.resolve_runtime_issue.side_effect = ApiError(403, f"denied {SECRET}")
        window._run_runtime_issue_step(dialog, "issue_1", "fixed")
        self.drain()
        shown = mock_critical.call_args[0][2]
        self.assertIn("denied", shown)
        self.assertNotIn(SECRET, shown)
        dialog.set_busy.assert_called_with(False)
        window._issues_dialog = None
        self.client.get_runtime_issues.side_effect = ApiError(403, "no")
        window._open_runtime_issues()
        self.drain()
        self.assertTrue(window.dashboard_view.btn_runtime_issues.isEnabled())
        self.assertEqual(mock_critical.call_count, 2)


if __name__ == "__main__":
    unittest.main()
