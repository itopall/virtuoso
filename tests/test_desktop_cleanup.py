"""Desktop cleanup plan and execute (#88 P2-3).

The daemon is a ``MagicMock(spec=DesktopApiClient)`` or a real
CoordinationService over an empty project; nothing is deleted.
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

from virtuoso.core.models import (  # noqa: E402
    CleanupAction,
    CleanupActionStatus,
    CleanupActionType,
    CleanupCandidate,
    CleanupPlan,
    CleanupPlanStatus,
)
from virtuoso.gateways.web import (  # noqa: E402
    CLEANUP_CANDIDATE_LIMIT,
    CLEANUP_PLAN_LIMIT,
    _cleanup_state_view,
)
from virtuoso.ui.desktop.api_client import ApiError, DesktopApiClient  # noqa: E402
from virtuoso.ui.desktop.dialogs import (  # noqa: E402
    CleanupDialog,
    CleanupExecuteConfirmDialog,
    cleanup_plan_text,
    format_bytes,
)
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow  # noqa: E402
from virtuoso.ui.desktop.worktree_view import WorktreePanel  # noqa: E402

SECRET = "ghp_" + "Q" * 36


def candidate(index=0, *, eligible=True, reason="retention_eligible", path="/w/task_1"):
    return CleanupCandidate(
        candidate_id=f"c{index}", project="demo",
        action_type=CleanupActionType.REMOVE_TASK_WORKTREE, resource_id=f"ws{index}",
        task_id=f"task_{index}", category="failed_workspace", path=path, branch="virtuoso/t",
        age_seconds=86400 * 3, eligible=eligible, reason=reason, estimated_reclaim_bytes=2048,
        warnings=[f"warn {SECRET}"], expected={"head": "a" * 40},
    )


def action(status=CleanupActionStatus.PENDING, reason=None):
    return CleanupAction(
        action_id="a1", action_type=CleanupActionType.DELETE_TASK_BRANCH, resource_id="ws0",
        task_id="task_0", path="/w/task_0", branch="virtuoso/t", category="failed_workspace",
        expected={"head": "b" * 40}, estimated_reclaim_bytes=10, status=status,
        result_reason=reason,
    )


def plan(plan_id="cleanup_1", status=CleanupPlanStatus.READY, created="2026-12-01T00:00:00",
         actions=None, failure=None):
    return CleanupPlan(
        schema_version=1, plan_id=plan_id, project="demo", created_at=created,
        created_by="operator:local", status=status,
        actions=[action()] if actions is None else actions,
        warnings=[f"ws9:cleanup_history_not_terminal {SECRET}"], estimated_reclaim_bytes=10,
        failure_reason=failure,
    )


def state(*, can_plan=True, can_execute=True, candidates=None, plans=None, issues=()):
    return _cleanup_state_view(
        [candidate()] if candidates is None else candidates,
        [plan()] if plans is None else plans,
        list(issues), can_plan=can_plan, can_execute=can_execute,
    )


class CleanupStateViewTests(unittest.TestCase):
    def test_view_is_selected_redacted_and_flagged(self):
        result = _cleanup_state_view(
            [candidate(path=f"/w/{SECRET}"), candidate(1, eligible=False,
                                                       reason="cleanup_history_not_terminal")],
            [
                plan("old", CleanupPlanStatus.EXECUTED, "2026-11-01T00:00:00"),
                plan("new", CleanupPlanStatus.READY, "2026-12-02T00:00:00",
                     failure=f"boom {SECRET}"),
                plan("empty", CleanupPlanStatus.READY, "2026-12-01T00:00:00", actions=[]),
                plan("auth", CleanupPlanStatus.AUTHORIZED, "2026-11-15T00:00:00"),
            ],
            [f"bad json {SECRET}"], can_plan=True, can_execute=True,
        )
        self.assertEqual(result["can"], {"plan": True, "execute": True})
        self.assertEqual([p["plan_id"] for p in result["plans"]], ["new", "empty", "auth", "old"])
        self.assertEqual([p["can_execute"] for p in result["plans"]], [True, False, True, False])
        text = repr(result)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("expected", result["candidates"][0])
        self.assertNotIn("expected", result["plans"][0]["actions"][0])
        self.assertNotIn("a" * 40, text)
        self.assertEqual(result["candidates"][1]["reason"], "cleanup_history_not_terminal")
        self.assertEqual((result["candidate_count"], result["plan_count"], result["issue_count"]), (2, 4, 1))
        self.assertEqual(result["plans"][0]["actions"][0]["action_type"], "delete_task_branch")

    def test_execute_flag_needs_the_capability_and_lists_are_bounded(self):
        denied = state(can_execute=False)
        self.assertFalse(denied["plans"][0]["can_execute"])
        self.assertEqual(denied["can"], {"plan": True, "execute": False})
        many = state(
            candidates=[candidate(i) for i in range(CLEANUP_CANDIDATE_LIMIT + 5)],
            plans=[plan(f"p{i}") for i in range(CLEANUP_PLAN_LIMIT + 5)],
        )
        self.assertEqual(len(many["candidates"]), CLEANUP_CANDIDATE_LIMIT)
        self.assertEqual(len(many["plans"]), CLEANUP_PLAN_LIMIT)
        self.assertEqual(many["candidate_count"], CLEANUP_CANDIDATE_LIMIT + 5)

    def test_state_route_with_a_real_coordination_service(self):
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
        from virtuoso.vcs.publish import GitPublishManager
        from virtuoso.vcs.worktree import GitWorktreeManager

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            projects = root / "projects"
            ProjectStore.from_name(projects, "demo").initialize()
            coord = CoordinationService(
                repository_root=root, projects_root=projects,
                agent_registry=AgentRegistry.from_file(default_agent_config_path()),
                authorization=AuthorizationService(bootstrap_authorization_policy(
                    web_principal_id="operator:local", telegram_user_id=0)),
                workspace_manager=GitWorktreeManager(projects, projects / ".virtuoso" / "worktrees"),
                publish_vcs=GitPublishManager(projects, projects / ".virtuoso" / "integration"),
            )
            settings = Settings(
                repository_root=root, projects_root=projects,
                agent_config=default_agent_config_path(), plugin_root=root / "plugins",
                web_principal="operator:local",
            )
            client = TestClient(legacy_create_app(settings=settings, service=coord))
            response = client.get("/cleanup/demo/state.json")
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual((body["candidates"], body["plans"], body["issues"]), ([], [], []))
            # The bootstrap operator only reads; plan/execute belong to the maintainer role (ADR 0013).
            self.assertEqual(body["can"], {"plan": False, "execute": False})
            with patch.object(coord, "can", return_value=True):
                granted = client.get("/cleanup/demo/state.json").json()
            self.assertEqual(granted["can"], {"plan": True, "execute": True})
            with patch.object(coord, "discover_cleanup_candidates", side_effect=ValueError("bad")):
                self.assertEqual(client.get("/cleanup/demo/state.json").status_code, 400)
            stranger = Principal("operator:stranger", PrincipalType.OPERATOR, "S", PrincipalSource.WEB, True)
            try:
                coord.authorization.require(stranger, Capability.CLEANUP_READ, "demo")
            except AuthorizationDenied as error:
                denial = error
            with patch.object(coord, "discover_cleanup_candidates", side_effect=denial):
                self.assertEqual(client.get("/cleanup/demo/state.json").status_code, 403)


class CleanupClientTests(unittest.TestCase):
    @patch.object(DesktopApiClient, "request")
    def test_calls_map_to_daemon_routes(self, mock_request):
        client = DesktopApiClient()
        mock_request.return_value = {"status": "ready"}
        self.assertEqual(client.get_cleanup_state("my p"), {"status": "ready"})
        mock_request.assert_called_with("GET", "/cleanup/my%20p/state.json")
        client.create_cleanup_plan("my p")
        mock_request.assert_called_with("POST", "/cleanup/my%20p/plans", data={})
        client.execute_cleanup_plan("my p", "c/1")
        mock_request.assert_called_with("POST", "/cleanup/my%20p/plans/c%2F1/execute", data={})
        mock_request.reset_mock()
        with self.assertRaises(ValueError):
            client.execute_cleanup_plan("p", "")
        mock_request.assert_not_called()
        mock_request.return_value = "odd"
        self.assertEqual(client.get_cleanup_state("p"), {})
        self.assertEqual(client.create_cleanup_plan("p"), {})
        self.assertEqual(client.execute_cleanup_plan("p", "x"), {})


class CleanupTextTests(unittest.TestCase):
    def test_bytes_and_plan_text(self):
        self.assertEqual(format_bytes(0), "0 B")
        self.assertEqual(format_bytes("bad"), "0 B")
        self.assertEqual(format_bytes(2048), "2.0 KB")
        self.assertEqual(format_bytes(5 * 1024 ** 4), "5120.0 GB")
        view = state(plans=[plan(status=CleanupPlanStatus.FAILED, failure="cleanup_plan_stale",
                                 actions=[action(CleanupActionStatus.FAILED, "dirty")])])
        text = cleanup_plan_text({**view["plans"][0], "authorized_by": "op",
                                  "executed_at": "2026-12-02", "actual_reclaim_bytes": 5})
        for expected in ("durum failed", "Hata: cleanup_plan_stale", "Görev dalını sil",
                         "(dal: virtuoso/t)", "· failed · dirty", "Yetkilendiren: op",
                         "Çalıştırıldı: 2026-12-02", "Uyarılar:"):
            self.assertIn(expected, text)
        self.assertIn("Plan: -", cleanup_plan_text("not-a-dict"))


class CleanupDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def dialog(self, view):
        dialog = CleanupDialog("demo", view)
        self.addCleanup(dispose_widget, dialog)
        emitted = []
        dialog.plan_requested.connect(lambda: emitted.append(("plan", "")))
        dialog.execute_requested.connect(lambda plan_id: emitted.append(("execute", plan_id)))
        dialog.refresh_requested.connect(lambda: emitted.append(("refresh", "")))
        return dialog, emitted

    def test_buttons_follow_daemon_flags(self):
        dialog, emitted = self.dialog(state())
        self.assertTrue(dialog.btn_plan.isEnabled())
        self.assertTrue(dialog.btn_execute.isEnabled())
        self.assertEqual(dialog.candidates.rowCount(), 1)
        self.assertEqual(dialog.candidates.item(0, 3).text(), "evet")
        self.assertIn("Aday: 1 (uygun: 1)", dialog.lbl_summary.text())
        dialog.btn_plan.click()
        dialog.btn_refresh.click()
        self.assertEqual(emitted, [("plan", ""), ("refresh", "")])
        dialog.set_busy(True)
        for button in (dialog.btn_plan, dialog.btn_execute, dialog.btn_refresh):
            self.assertFalse(button.isEnabled())
        dialog._on_plan_clicked()
        dialog._on_refresh_clicked()
        dialog._on_execute_clicked()
        self.assertEqual(len(emitted), 2)

        for view, plan_on, execute_on in (
            (state(can_plan=False, can_execute=False), False, False),
            (state(candidates=[candidate(eligible=False)]), False, True),
            (state(plans=[plan(status=CleanupPlanStatus.EXECUTED)]), True, False),
            (state(plans=[]), True, False),
            ("not-a-dict", False, False),
        ):
            dialog.set_busy(False)
            dialog.set_state(view)
            self.assertEqual((dialog.btn_plan.isEnabled(), dialog.btn_execute.isEnabled()),
                             (plan_on, execute_on), view)
        self.assertIn("Henüz temizlik planı yok", dialog.plan_details.toPlainText())

    def test_summary_shows_truncation_and_issues(self):
        view = state(issues=["bad record"])
        view["candidate_count"] = 7
        dialog, _ = self.dialog(view)
        summary = dialog.lbl_summary.text()
        self.assertIn("ilk 1 aday", summary)
        self.assertIn("okunamayan plan kaydı: 1", summary)
        self.assertIn("bad record", summary)

    def test_selection_survives_refresh(self):
        view = state(plans=[plan("a", created="2026-12-02"), plan("b", created="2026-12-01")])
        dialog, _ = self.dialog(view)
        self.assertEqual(dialog.selected_plan_id(), "a")
        dialog.plans.setCurrentRow(1)
        self.assertEqual(dialog.selected_plan_id(), "b")
        self.assertIn("Plan: b", dialog.plan_details.toPlainText())
        dialog.set_state(view)
        self.assertEqual(dialog.selected_plan_id(), "b")
        dialog.set_state(state(plans=[plan("c")]))
        self.assertEqual(dialog.selected_plan_id(), "c")

    @patch("virtuoso.ui.desktop.dialogs.CleanupExecuteConfirmDialog")
    def test_execute_needs_the_separate_confirmation(self, mock_confirm):
        dialog, emitted = self.dialog(state())
        mock_confirm.return_value.exec.return_value = QDialog.Rejected
        dialog.btn_execute.click()
        self.assertEqual(emitted, [])
        self.assertEqual(mock_confirm.call_args[0][0], "demo")
        mock_confirm.return_value.deleteLater.assert_called()
        mock_confirm.return_value.exec.return_value = QDialog.Accepted
        dialog.btn_execute.click()
        self.assertEqual(emitted, [("execute", "cleanup_1")])

    def test_confirm_dialog_requires_the_checkbox(self):
        view = state()["plans"][0]
        confirm = CleanupExecuteConfirmDialog("demo", view)
        self.addCleanup(dispose_widget, confirm)
        self.assertFalse(confirm.btn_execute.isEnabled())
        from PySide6.QtWidgets import QLabel
        self.assertTrue(any("GERİ ALINAMAZ" in label.text() for label in confirm.findChildren(QLabel)))
        self.assertIn("Görev dalını sil", confirm.details.toPlainText())
        confirm._on_accept()
        self.assertEqual(confirm.result(), 0)
        confirm.confirm.setChecked(True)
        self.assertTrue(confirm.btn_execute.isEnabled())
        confirm._on_accept()
        self.assertEqual(confirm.result(), QDialog.Accepted)
        blocked = CleanupExecuteConfirmDialog("demo", {**view, "can_execute": False})
        self.addCleanup(dispose_widget, blocked)
        blocked.confirm.setChecked(True)
        self.assertFalse(blocked.btn_execute.isEnabled())


class CleanupPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def test_button_needs_project_connection_and_idle(self):
        panel = WorktreePanel()
        self.addCleanup(dispose_widget, panel)
        emitted = []
        panel.cleanup_requested.connect(lambda: emitted.append(1))
        self.assertFalse(panel.btn_cleanup.isEnabled())
        panel.set_sync_project("demo")
        self.assertTrue(panel.btn_cleanup.isEnabled())
        panel.btn_cleanup.click()
        self.assertEqual(emitted, [1])
        panel.set_cleanup_busy(True)
        self.assertFalse(panel.btn_cleanup.isEnabled())
        panel._on_cleanup_clicked()
        panel.set_cleanup_busy(False)
        panel.set_connection_status(False)
        self.assertFalse(panel.btn_cleanup.isEnabled())
        self.assertEqual(emitted, [1])


class CleanupMainWindowTests(unittest.TestCase):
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
        self.window.selected_project = "demo"
        self.window.worktree_panel.set_sync_project("demo")

    def drain(self):
        for _ in range(3):
            self.window.thread_pool.waitForDone(5000)
            self.app.processEvents()

    @patch("virtuoso.ui.desktop.main_window.CleanupDialog")
    def test_open_reads_state_and_shows_dialog(self, mock_dialog):
        view = state()
        self.client.get_cleanup_state.return_value = view
        self.window.worktree_panel.cleanup_requested.emit()
        self.drain()
        self.client.get_cleanup_state.assert_called_with("demo")
        self.assertEqual(mock_dialog.call_args[0][:2], ("demo", view))
        mock_dialog.return_value.exec.assert_called_once()
        self.assertIsNone(self.window._cleanup_dialog)
        self.assertTrue(self.window.worktree_panel.btn_cleanup.isEnabled())

        # A project switch while loading drops the result.
        mock_dialog.reset_mock()
        self.window._on_cleanup_state_for_dialog("other", view)
        mock_dialog.assert_not_called()
        self.window.selected_project = None
        self.window._open_cleanup()
        self.drain()
        mock_dialog.assert_not_called()

    def test_steps_run_then_reload_state(self):
        window = self.window
        dialog = MagicMock()
        dialog.project = "demo"
        window._cleanup_dialog = dialog
        view = state()
        self.client.get_cleanup_state.return_value = view
        self.client.create_cleanup_plan.return_value = {"actions": [{}, {}]}
        self.client.execute_cleanup_plan.return_value = {"status": "failed",
                                                         "failure_reason": f"stale {SECRET}"}
        messages = []
        window.status_bar.showMessage = lambda text, *args: messages.append(text)
        window._run_cleanup_step("demo", "plan", "")
        self.drain()
        window._run_cleanup_step("demo", "execute", "cleanup_1")
        self.drain()
        window._run_cleanup_step("demo", "refresh", "")
        self.drain()
        self.client.create_cleanup_plan.assert_called_once_with("demo")
        self.client.execute_cleanup_plan.assert_called_once_with("demo", "cleanup_1")
        self.assertEqual(self.client.get_cleanup_state.call_count, 3)
        dialog.set_busy.assert_any_call(True)
        dialog.set_busy.assert_called_with(False)
        dialog.set_state.assert_called_with(view)
        self.assertIn("2 eylem", messages[0])
        self.assertIn("Temizlik planı: failed", messages[1])
        self.assertNotIn(SECRET, messages[1])
        # Another project's dialog or no dialog: nothing runs.
        window._run_cleanup_step("other", "plan", "")
        window._cleanup_dialog = None
        window._run_cleanup_step("demo", "plan", "")
        self.drain()
        self.client.create_cleanup_plan.assert_called_once()
        # A stale result for a closed dialog is dropped.
        window._on_cleanup_step_done(dialog, "plan", ({}, view))
        self.assertEqual(dialog.set_state.call_count, 3)
        window._cleanup_dialog = dialog
        window._on_cleanup_step_done(dialog, "refresh", "odd")
        dialog.set_state.assert_called_with({})

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    def test_failures_are_redacted_and_reload_state(self, mock_critical):
        window = self.window
        dialog = MagicMock()
        dialog.project = "demo"
        window._cleanup_dialog = dialog
        self.client.get_cleanup_state.return_value = {"plans": []}
        self.client.execute_cleanup_plan.side_effect = ApiError(409, f"cleanup_plan_stale {SECRET}")
        window._run_cleanup_step("demo", "execute", "cleanup_1")
        self.drain()
        shown = mock_critical.call_args[0][2]
        self.assertIn("cleanup_plan_stale", shown)
        self.assertNotIn(SECRET, shown)
        dialog.set_busy.assert_called_with(False)
        dialog.set_state.assert_called_with({"plans": []})
        # Loading the dialog state fails: the panel button comes back.
        self.client.get_cleanup_state.side_effect = ApiError(403, "denied")
        window._cleanup_dialog = None
        window._open_cleanup()
        self.drain()
        self.assertTrue(window.worktree_panel.btn_cleanup.isEnabled())
        self.assertEqual(mock_critical.call_count, 2)


if __name__ == "__main__":
    unittest.main()
