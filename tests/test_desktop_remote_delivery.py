"""Desktop remote delivery and PR creation flow (#88 P2-1).

The daemon is a ``MagicMock(spec=DesktopApiClient)`` or a real
CoordinationService with remote delivery disabled; nothing reaches a remote.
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

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from virtuoso.core.authorization import Capability  # noqa: E402
from virtuoso.gateways.web import _remote_delivery_view  # noqa: E402
from virtuoso.ui.desktop.api_client import ApiError, DesktopApiClient  # noqa: E402
from virtuoso.ui.desktop.dialogs import RemoteDeliveryDialog, remote_next_step  # noqa: E402
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow  # noqa: E402

ALL = {"propose": True, "preflight": True, "deliver": True, "pr_propose": True, "pr_create": True}


def view(deliveries=(), prs=(), *, enabled=True, github=True, can=None):
    return {"enabled": enabled, "github_pr_enabled": github, "can": dict(can or ALL),
            "deliveries": list(deliveries), "pull_requests": list(prs)}


def delivery(status, created="2026-12-01T00:00:00", delivery_id="d1", publish="pub1"):
    return {"delivery_id": delivery_id, "source_publish_id": publish, "status": status,
            "created_at": created, "remote_name": "origin", "remote_branch": "virtuoso/x",
            "target_branch": "master", "source_commit": "a" * 40, "divergence": "remote_target_behind"}


def pr(status, delivery_id="d1", url=None):
    return {"pr_record_id": "pr1", "delivery_id": delivery_id, "status": status,
            "created_at": "2026-12-01T00:01:00", "remote_pr_url": url}


class RemoteNextStepTests(unittest.TestCase):
    def test_steps_follow_the_record_states(self):
        cases = [
            (view(), ("propose_delivery", "pub1", False)),
            (view([delivery("proposed")]), ("preflight_delivery", "d1", False)),
            (view([delivery("failed")]), ("preflight_delivery", "d1", False)),
            (view([delivery("ready")]), ("deliver", "d1", True)),
            (view([delivery("pushed")]), ("propose_pr", "d1", False)),
            (view([delivery("pushed")], [pr("proposed")]), ("preflight_pr", "pr1", False)),
            (view([delivery("pushed")], [pr("ready")]), ("create_pr", "pr1", True)),
        ]
        for state, (step, subject, outward) in cases:
            result = remote_next_step(state, "pub1")
            self.assertEqual((result["step"], result["subject_id"], result["outward"]),
                             (step, subject, outward), state)
            self.assertTrue(result["enabled"])

    def test_nothing_to_do_or_not_allowed(self):
        idle = [
            view(enabled=False),
            view([delivery("checking")]),
            view([delivery("authorized")]),
            view([delivery("weird")]),
            view([delivery("pushed")], github=False),
            view([delivery("pushed")], [pr("created", url="https://github.com/a/b/pull/1")]),
            view([delivery("pushed")], [pr("authorized")]),
            "not-a-dict",
        ]
        for state in idle:
            result = remote_next_step(state, "pub1")
            self.assertIsNone(result["step"], state)
            self.assertFalse(result["enabled"])
        created = remote_next_step(view([delivery("pushed")], [pr("created", url="https://x/pull/1")]), "pub1")
        self.assertIn("https://x/pull/1", created["tip"])
        denied = remote_next_step(view([delivery("ready")], can={**ALL, "deliver": False}), "pub1")
        self.assertEqual((denied["step"], denied["enabled"]), (None, False))

    def test_latest_live_delivery_and_other_publishes(self):
        state = view([
            delivery("pushed", "2026-12-01T00:00:00", "old"),
            delivery("cancelled", "2026-12-03T00:00:00", "gone"),
            delivery("ready", "2026-12-02T00:00:00", "new"),
            delivery("proposed", "2026-12-04T00:00:00", "other", publish="pub2"),
        ])
        result = remote_next_step(state, "pub1")
        self.assertEqual((result["step"], result["subject_id"]), ("deliver", "new"))


class RemoteDeliveryViewTests(unittest.TestCase):
    def test_view_is_selected_filtered_and_redacted(self):
        secret = "ghp_" + "Q" * 36
        details = {
            "enabled": True, "github_pr_enabled": False,
            "deliveries": [
                {**delivery("failed"), "failure_reason": f"remote_auth_unavailable {secret}",
                 "remote_url": "https://github.com/acme/demo.git", "local_target_head": "x",
                 "source_provenance": {"task_id": "task_1"},
                 "preflight_result": {"divergence": "diverged", "internal": "x"}},
                delivery("proposed", delivery_id="d2", publish="pub2"),
            ],
            "pull_requests": [pr("proposed"), pr("proposed", delivery_id="d2")],
        }
        result = _remote_delivery_view(
            details, frozenset({Capability.REMOTE_DELIVERY_PROPOSE, Capability.REMOTE_PR_READ}),
            publish_id="pub1",
        )
        self.assertEqual(result["can"], {"propose": True, "preflight": False, "deliver": False,
                                         "pr_propose": False, "pr_create": False})
        self.assertEqual([d["delivery_id"] for d in result["deliveries"]], ["d1"])
        self.assertEqual(len(result["pull_requests"]), 1)
        item = result["deliveries"][0]
        self.assertEqual((item["task_id"], item["divergence"]), ("task_1", "diverged"))
        self.assertNotIn(secret, item["failure_reason"])
        self.assertNotIn("local_target_head", item)
        self.assertNotIn("preflight_result", item)
        everything = _remote_delivery_view(details, frozenset())
        self.assertEqual(len(everything["deliveries"]), 2)

    def test_state_route_with_a_real_coordination_service(self):
        from fastapi.testclient import TestClient
        from web_legacy_fixture import legacy_create_app

        from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
        from virtuoso.configuration import Settings
        from virtuoso.core.authorization import AuthorizationService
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
            client = TestClient(legacy_create_app(settings=settings, service=coord))
            response = client.get("/remote/demo/state.json", params={"publish_id": "pub1"})
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertFalse(body["enabled"])
            self.assertEqual((body["deliveries"], body["pull_requests"]), ([], []))
            with patch.object(coord, "get_remote_delivery_records", side_effect=ValueError("bad")):
                self.assertEqual(client.get("/remote/demo/state.json").status_code, 400)
            from virtuoso.core.authorization import (
                AuthorizationDenied, Principal, PrincipalSource, PrincipalType,
            )
            stranger = Principal("operator:stranger", PrincipalType.OPERATOR, "S", PrincipalSource.WEB, True)
            try:
                coord.authorization.require(stranger, Capability.REMOTE_READ, "demo")
            except AuthorizationDenied as error:
                denial = error
            with patch.object(coord, "get_remote_delivery_records", side_effect=denial):
                self.assertEqual(client.get("/remote/demo/state.json").status_code, 403)
            # The bootstrap web principal also holds the remote publisher role.
            self.assertEqual(set(body["can"]), {"propose", "preflight", "deliver", "pr_propose", "pr_create"})
            self.assertTrue(body["can"]["propose"])
            self.assertTrue(body["can"]["deliver"])


class RemoteClientTests(unittest.TestCase):
    @patch.object(DesktopApiClient, "request")
    def test_steps_map_to_daemon_routes(self, mock_request):
        client = DesktopApiClient()
        mock_request.return_value = {"status": "ready", "failure_reason": None, "body_summary": "x"}
        expected = {
            "propose_delivery": ("/remote/my%20p/deliveries",
                                 {"subject_type": "task_publish", "source_publish_id": "s/1"}),
            "preflight_delivery": ("/remote/my%20p/deliveries/s%2F1/preflight", {}),
            "deliver": ("/remote/my%20p/deliveries/s%2F1/push", {"confirm": "push_exact_commit"}),
            "propose_pr": ("/remote/my%20p/deliveries/s%2F1/pull-requests", {}),
            "preflight_pr": ("/remote/my%20p/pull-requests/s%2F1/preflight", {}),
            "create_pr": ("/remote/my%20p/pull-requests/s%2F1/create", {"confirm": "create_pull_request"}),
        }
        for step, (path, data) in expected.items():
            result = client.run_remote_step("my p", step, "s/1")
            mock_request.assert_called_with("POST", path, data=data)
            self.assertEqual(result, {"status": "ready", "failure_reason": None, "remote_pr_url": None})
        mock_request.reset_mock()
        for step, subject in (("merge", "x"), ("deliver", "")):
            with self.assertRaises(ValueError):
                client.run_remote_step("p", step, subject)
        mock_request.assert_not_called()
        mock_request.return_value = "odd"
        self.assertEqual(client.run_remote_step("p", "deliver", "d")["status"], "unknown")
        self.assertEqual(client.get_remote_delivery_state("p"), {})
        mock_request.assert_called_with("GET", "/remote/p/state.json", params=None)
        client.get_remote_delivery_state("p", "pub1")
        mock_request.assert_called_with("GET", "/remote/p/state.json", params={"publish_id": "pub1"})


class RemoteDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def dialog(self, state):
        dialog = RemoteDeliveryDialog("proj1", "task_1", "pub1", state)
        self.addCleanup(dispose_widget, dialog)
        emitted = []
        dialog.step_requested.connect(lambda step, subject: emitted.append((step, subject)))
        return dialog, emitted

    def test_local_step_runs_without_extra_confirmation(self):
        dialog, emitted = self.dialog(view())
        self.assertFalse(dialog.confirm_outward.isEnabled())
        self.assertTrue(dialog.btn_step.isEnabled())
        self.assertIn("Henüz teslim kaydı yok", dialog.summary.toPlainText())
        dialog.btn_step.click()
        self.assertEqual(emitted, [("propose_delivery", "pub1")])
        dialog.set_busy(True)
        self.assertFalse(dialog.btn_step.isEnabled())
        self.assertEqual(dialog.btn_step.text(), "Çalışıyor...")
        dialog._on_step_clicked()
        self.assertEqual(len(emitted), 1)

    @patch("virtuoso.ui.desktop.dialogs.QMessageBox.question")
    def test_outward_step_needs_checkbox_and_question(self, mock_question):
        dialog, emitted = self.dialog(view([delivery("ready", )]))
        self.assertTrue(dialog.confirm_outward.isEnabled())
        self.assertFalse(dialog.btn_step.isEnabled())
        dialog._on_step_clicked()
        mock_question.assert_not_called()
        dialog.confirm_outward.setChecked(True)
        self.assertTrue(dialog.btn_step.isEnabled())
        mock_question.return_value = QMessageBox.No
        dialog.btn_step.click()
        self.assertEqual(emitted, [])
        mock_question.return_value = QMessageBox.Yes
        dialog.btn_step.click()
        self.assertEqual(emitted, [("deliver", "d1")])
        # New state resets the confirmation.
        dialog.set_state(view([{**delivery("pushed"), "failure_reason": "x"}],
                              [pr("ready") | {"failure_reason": "y"}]))
        self.assertFalse(dialog.confirm_outward.isChecked())
        self.assertIn("PR hatası: y", dialog.summary.toPlainText())
        self.assertIn("Teslim hatası: x", dialog.summary.toPlainText())
        self.assertEqual(dialog.next_step["step"], "create_pr")

    def test_idle_state_disables_everything(self):
        dialog, _ = self.dialog(view(enabled=False))
        self.assertFalse(dialog.btn_step.isEnabled())
        self.assertFalse(dialog.confirm_outward.isEnabled())


class RemoteMainWindowTests(unittest.TestCase):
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

    def test_action_only_for_a_published_task(self):
        window = self.window
        for detail, enabled in (
            ({"publish": {"publish_id": "pub1", "status": "published"}}, True),
            ({"publish": {"publish_id": "pub1", "status": "ready"}}, False),
            ({"publish": None}, False),
            ({}, False),
        ):
            window._apply_remote_delivery_action(detail, "proj1", "task_1")
            self.assertEqual(window.act_remote_delivery.isEnabled(), enabled, detail)
        window._apply_remote_delivery_action(
            {"publish": {"publish_id": "pub1", "status": "published"}}, "proj1", "task_1")
        window.selected_task_id = "task_other"
        self.assertIsNone(window._current_remote_publish())
        window._open_remote_delivery()
        self.drain()
        self.client.get_remote_delivery_state.assert_not_called()

    @patch("virtuoso.ui.desktop.main_window.RemoteDeliveryDialog")
    def test_open_and_run_steps(self, mock_dialog):
        window = self.window
        window._apply_remote_delivery_action(
            {"publish": {"publish_id": "pub1", "status": "published"}}, "proj1", "task_1")
        state = view([delivery("ready")])
        self.client.get_remote_delivery_state.return_value = state
        window.act_remote_delivery.trigger()
        self.drain()
        self.client.get_remote_delivery_state.assert_called_with("proj1", "pub1")
        self.assertEqual(mock_dialog.call_args[0][:4], ("proj1", "task_1", "pub1", state))
        mock_dialog.return_value.exec.assert_called_once()
        self.assertIsNone(window._remote_dialog)

        # Closing the dialog refreshes and reloads the (mock) task detail, which
        # clears the publish target; set the selection and target again.
        window.selected_project, window.selected_task_id = "proj1", "task_1"
        window._apply_remote_delivery_action(
            {"publish": {"publish_id": "pub1", "status": "published"}}, "proj1", "task_1")
        target = ("proj1", "task_1", "pub1")
        dialog = MagicMock()
        window._remote_dialog = dialog
        self.client.run_remote_step.return_value = {"status": "pushed"}
        messages = []
        window.status_bar.showMessage = lambda text, *args: messages.append(text)
        window._run_remote_step(target, "deliver", "d1")
        self.drain()
        self.client.run_remote_step.assert_called_once_with("proj1", "deliver", "d1")
        dialog.set_busy.assert_any_call(True)
        dialog.set_busy.assert_called_with(False)
        dialog.set_state.assert_called_with(state)
        self.assertTrue(any("deliver: pushed" in text for text in messages))

        # Deselected task: the step is not run.
        self.client.run_remote_step.reset_mock()
        window.selected_task_id = "task_other"
        window._run_remote_step(target, "deliver", "d1")
        self.drain()
        self.client.run_remote_step.assert_not_called()

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    def test_failed_step_is_redacted_and_state_reloaded(self, mock_critical):
        window = self.window
        window._apply_remote_delivery_action(
            {"publish": {"publish_id": "pub1", "status": "published"}}, "proj1", "task_1")
        dialog = MagicMock()
        window._remote_dialog = dialog
        secret = "ghp_" + "W" * 36
        self.client.run_remote_step.side_effect = ApiError(409, f"remote_branch_collision {secret}")
        state = view([delivery("failed")])
        self.client.get_remote_delivery_state.return_value = state
        window._run_remote_step(("proj1", "task_1", "pub1"), "deliver", "d1")
        self.drain()
        mock_critical.assert_called_once()
        self.assertIn("remote_branch_collision", mock_critical.call_args[0][2])
        self.assertNotIn(secret, mock_critical.call_args[0][2])
        dialog.set_busy.assert_called_with(False)
        dialog.set_state.assert_called_with(state)


if __name__ == "__main__":
    unittest.main()
