"""Desktop redaction gaps (#76) and the Agent Control Center API boundary (#91)."""

import ast
import inspect
import unittest
from unittest import mock

import env_guards  # noqa: E402
from qt_cleanup import dispose_widget  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtWidgets import QApplication  # noqa: E402

from test_web_live_task_view import NOISY_OUTPUT, SECRETS  # noqa: E402
from virtuoso.ui.desktop import agents_view as agents_module  # noqa: E402
from virtuoso.ui.desktop import execution_view as execution_module  # noqa: E402
from virtuoso.ui.desktop.agents_view import (  # noqa: E402
    AGENT_KEYS,
    AgentsView,
    fetch_agent_snapshot,
)
from virtuoso.ui.desktop.execution_view import (  # noqa: E402
    ERROR_DISPLAY_MAX_CHARS,
    ExecutionRunDetailsPanel,
    resolve_canonical_run,
    task_error_text,
)
from virtuoso.ui.desktop.api_client import DesktopApiClient  # noqa: E402
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow  # noqa: E402
from virtuoso.ui.desktop.sessions_view import SessionsPanel  # noqa: E402


def _assert_clean(case, text):
    for secret in SECRETS:
        case.assertNotIn(secret, text)


def _detail(**state):
    base = {"id": "task_1", "project": "demo", "status": "failed", "attempt": 1}
    base.update(state)
    return {"state": base, "runs": []}


class FakeClient:
    def __init__(self, telemetry=None, probe_error=None):
        self.telemetry = telemetry if telemetry is not None else {
            "agent_stats": {"codex": {"runs": 2, "success": 1, "failed": 1, "active_runs": []}},
            "quota_events": [{"agent": "codex", "message": "usage limit [REDACTED]"}],
            "fallback_events": [],
            "routing_decisions": [],
        }
        self.probe_error = probe_error
        self.probed = []

    def get_agent_telemetry(self):
        return self.telemetry

    def probe_agent(self, agent):
        self.probed.append(agent)
        if self.probe_error:
            raise self.probe_error
        return {"available": True, "cli_status": f"Kurulu ({agent})", "auth_desc": "ok"}


class AgentsViewApiBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        QApplication.processEvents()

    def test_module_has_no_disk_or_subprocess_access(self):
        tree = ast.parse(inspect.getsource(agents_module))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertFalse(imported & {"subprocess", "shutil", "pathlib", "os", "json"})
        self.assertNotIn('Path("projects")', inspect.getsource(agents_module))

    def test_snapshot_without_probe_only_reads_telemetry(self):
        client = FakeClient()
        snapshot = fetch_agent_snapshot(client, probe=False)
        self.assertEqual(snapshot["telemetry"], client.telemetry)
        self.assertIsNone(snapshot["probes"])
        self.assertEqual(client.probed, [])

    def test_snapshot_probe_failure_hides_error_text(self):
        client = FakeClient(probe_error=RuntimeError(f"detail {SECRETS[0]}"))
        snapshot = fetch_agent_snapshot(client, probe=True)
        self.assertEqual(client.probed, list(AGENT_KEYS))
        _assert_clean(self, repr(snapshot))
        self.assertIn("RuntimeError", snapshot["probes"]["codex"]["auth_desc"])

    def test_refresh_runs_off_ui_thread_and_renders_api_data(self):
        client = FakeClient()
        view = AgentsView(SessionsPanel(), api_client=client, auto_probe=False)
        pool = mock.Mock()
        with mock.patch.object(agents_module.QThreadPool, "globalInstance", return_value=pool):
            view.refresh_telemetry(silent=True, probe=True)
        worker = pool.start.call_args.args[0]
        self.assertEqual(client.probed, [])  # nothing ran on the calling thread
        worker.run()
        QApplication.processEvents()
        self.assertEqual(client.probed, list(AGENT_KEYS))
        self.assertEqual(view.agent_stats["codex"]["runs"], 2)
        self.assertIn("Kurulu (codex)", view.card_codex.lbl_cli.text())
        self.assertFalse(view._fetch_in_flight)
        view.deleteLater()

    def test_poll_update_does_not_probe(self):
        view = AgentsView(SessionsPanel(), api_client=FakeClient(), auto_probe=False)
        with mock.patch.object(view, "refresh_telemetry") as refresh:
            view.update_data(sessions=[], tasks=[])
        refresh.assert_called_once_with(silent=True, probe=False)
        view.deleteLater()

    def test_without_client_shows_offline_state(self):
        view = AgentsView(SessionsPanel(), api_client=None, auto_probe=True)
        self.assertIn("DAEMON", view.card_claude.lbl_status.text())
        self.assertIn("Daemon yanıtı yok", view.lbl_summary_kpi.text())
        view.deleteLater()

    def test_initial_summary_is_loading_not_invented_numbers(self):
        view = AgentsView(SessionsPanel(), api_client=FakeClient(), auto_probe=False)
        try:
            text = view.lbl_summary_kpi.text()
            self.assertIn("Yükleniyor", text)
            for invented in ("Geçmiş Kota Olayı", "Fallback", "Kurulu", "Aktif Run"):
                self.assertNotIn(invented, text)
        finally:
            dispose_widget(view)


class ErrorTextRedactionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_task_error_text_keeps_empty_values(self):
        self.assertEqual(task_error_text({}), "")
        self.assertEqual(task_error_text({"last_error_message": None, "error": ""}), "")
        self.assertEqual(task_error_text({"last_error": "boom"}), "boom")

    def test_canonical_run_error_is_redacted(self):
        for key in ("last_error_message", "last_error", "error"):
            canon = resolve_canonical_run(_detail(**{key: NOISY_OUTPUT}), {"attempts": []})
            _assert_clean(self, canon["error_message"])
            self.assertIn("agent finished", canon["error_message"])

    def test_canonical_run_empty_error_stays_empty(self):
        canon = resolve_canonical_run(_detail(), {"attempts": []})
        self.assertEqual(canon["error_message"], "")

    def test_attempt_error_message_is_redacted(self):
        logs = {"attempts": [{"attempt": 1, "agent": "codex", "error_message": NOISY_OUTPUT}]}
        canon = resolve_canonical_run(_detail(), logs)
        _assert_clean(self, canon["error_message"])

    def test_run_details_label_redacts_before_bounding(self):
        # Secret starts just before the display bound: cut-then-redact would
        # leave a prefix that no pattern recognises.
        # The label is checked on its own, so the raw value is fed past the
        # view-model redaction.
        error = "x" * (ERROR_DISPLAY_MAX_CHARS - 15) + f" {SECRETS[0]}"

        def raw_canon(detail, logs, target_attempt=None):
            return {**resolve_canonical_run(detail, logs, target_attempt), "error_message": error}

        panel = ExecutionRunDetailsPanel()
        with mock.patch.object(execution_module, "resolve_canonical_run", side_effect=raw_canon):
            panel.update_run_details(_detail(), {"attempts": []}, "demo", "task_1")
        text = panel.lbl_error_msg.text()
        for size in range(8, len(SECRETS[0]) + 1):
            self.assertNotIn(SECRETS[0][:size], text)
        panel.deleteLater()

    def test_main_window_task_detail_error_is_redacted(self):
        client = mock.MagicMock(spec=DesktopApiClient)
        client.base_url = "http://127.0.0.1:8000"
        client.socket_path = None
        client.is_uds = False
        window = VirtuosoMainWindow(api_client=client, refresh_interval_ms=0, auto_fetch=False)
        try:
            window._handle_task_detail_loaded((_detail(last_error=NOISY_OUTPUT), {"attempts": []}))
            _assert_clean(self, window.lbl_error.text())
            self.assertIn("agent finished", window.lbl_error.text())
            window._handle_task_detail_loaded((_detail(), {"attempts": []}))
            self.assertEqual(window.lbl_error.text(), "-")
        finally:
            dispose_widget(window)
            QApplication.processEvents()


if __name__ == "__main__":
    unittest.main()
