"""Unit and regression tests for Virtuoso Desktop M1b visual DAG, live sessions, and logs."""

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

from PySide6.QtWidgets import QApplication

from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.configuration import Settings
from virtuoso.core.authorization import (
    AuthorizationDenied,
    AuthorizationService,
)
from virtuoso.core.task_service import CoordinationService
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.storage.authorization_policy import bootstrap_authorization_policy
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.ui.desktop.api_client import DesktopApiClient, ApiError
from virtuoso.ui.desktop.dag_view import DagPanel
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow


class TestDesktopM1b(unittest.TestCase):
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

        self.sample_dag = {
            "project": "sample-project",
            "goal_id": "goal_100",
            "has_cycle": False,
            "cycle_nodes": [],
            "missing_nodes": [],
            "nodes": [
                {
                    "node_id": "task_a",
                    "task_id": "task_a",
                    "node_key": "task_a",
                    "title": "Build Infrastructure",
                    "derived_status": "succeeded",
                    "agent": "codex",
                    "attempt": 1,
                },
                {
                    "node_id": "task_b",
                    "task_id": "task_b",
                    "node_key": "task_b",
                    "title": "Deploy Service",
                    "derived_status": "running",
                    "agent": "antigravity",
                    "attempt": 2,
                },
            ],
            "edges": [
                {
                    "prerequisite": "task_a",
                    "dependent": "task_b",
                    "type": "completion",
                }
            ],
        }

    def test_dag_panel_renders_nodes_and_edges(self):
        panel = DagPanel()
        self.addCleanup(dispose_widget, panel)
        panel.set_graph_data(self.sample_dag)

        self.assertIn("2 düğüm", panel.lbl_stats.text())
        self.assertIn("1 bağlantı", panel.lbl_stats.text())
        self.assertFalse(panel.warning_banner.isVisible())

        # Verify nodes exist in scene
        self.assertIn("task_a", panel.node_items)
        self.assertIn("task_b", panel.node_items)

        item_a = panel.node_items["task_a"]
        self.assertEqual(item_a.status, "succeeded")
        self.assertEqual(item_a.title, "Build Infrastructure")

        item_b = panel.node_items["task_b"]
        self.assertEqual(item_b.status, "running")
        self.assertEqual(item_b.attempt, 2)

        # Verify selection works
        panel.select_node("task_a")
        self.assertTrue(item_a.is_selected)
        self.assertFalse(item_b.is_selected)

    def test_dag_panel_empty_plan_safe(self):
        panel = DagPanel()
        self.addCleanup(dispose_widget, panel)
        panel.set_graph_data({"project": "empty-proj", "nodes": [], "edges": []})

        self.assertEqual(len(panel.node_items), 0)
        self.assertIn("0 düğüm", panel.lbl_stats.text())
        self.assertFalse(panel.warning_banner.isVisible())

    def test_dag_panel_missing_node_safe(self):
        panel = DagPanel()
        self.addCleanup(dispose_widget, panel)
        missing_dag = {
            "project": "proj",
            "has_cycle": False,
            "missing_nodes": ["task_ghost"],
            "nodes": [
                {"node_id": "task_x", "task_id": "task_x", "title": "Task X", "status": "queued"}
            ],
            "edges": [
                {"prerequisite": "task_ghost", "dependent": "task_x", "type": "completion"}
            ],
        }
        panel.set_graph_data(missing_dag)

        # Must display warning banner
        self.assertFalse(panel.warning_banner.isHidden())
        self.assertIn("eksik bağımlılık düğümü", panel.warning_banner.text())
        self.assertIn("task_ghost", panel.node_items)
        self.assertEqual(panel.node_items["task_ghost"].status, "missing")

    def test_dag_panel_cycle_detection_safe(self):
        panel = DagPanel()
        self.addCleanup(dispose_widget, panel)
        cyclic_dag = {
            "project": "proj-cycle",
            "has_cycle": True,
            "cycle_nodes": ["node_1", "node_2"],
            "missing_nodes": [],
            "nodes": [
                {"node_id": "node_1", "title": "Node 1", "status": "running"},
                {"node_id": "node_2", "title": "Node 2", "status": "queued"},
            ],
            "edges": [
                {"prerequisite": "node_1", "dependent": "node_2"},
                {"prerequisite": "node_2", "dependent": "node_1"},
            ],
        }
        panel.set_graph_data(cyclic_dag)

        self.assertFalse(panel.warning_banner.isHidden())
        self.assertIn("döngüsel bağımlılık", panel.warning_banner.text())

    def test_dag_node_selection_synchronizes_task_detail_and_logs(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.selected_project = "sample-project"
        window.dag_panel.set_graph_data(self.sample_dag)

        # Click node task_b on DAG
        with patch.object(window, "_async_load_task_detail") as mock_load:
            window._on_dag_node_selected("task_b")
            self.assertEqual(window.selected_task_id, "task_b")
            mock_load.assert_called_once_with("sample-project", "task_b")

    def test_stale_async_response_discarded_on_task_switch(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)

        # 1. User selects Task 1 (generation token 1)
        window._task_request_id = 1
        stale_detail = {
            "state": {
                "id": "task_1",
                "project": "sample-project",
                "status": "failed",
                "agent": "codex",
            }
        }
        stale_logs = {"content": "Stale log from task 1", "returned_lines": 1}

        # 2. Before task 1 response returns, user clicks Task 2 (generation token increments to 2)
        window._task_request_id = 2
        fresh_detail = {
            "state": {
                "id": "task_2",
                "project": "sample-project",
                "status": "running",
                "agent": "antigravity",
            }
        }
        fresh_logs = {"content": "Fresh log from task 2", "returned_lines": 1}

        # Task 2 returns first and is applied
        window._handle_task_detail_loaded((fresh_detail, fresh_logs, "sample-project", "task_2", 2))
        self.assertEqual(window.lbl_task_id.text(), "task_2")
        self.assertIn("Fresh log from task 2", window.log_text_edit.toPlainText())

        # Now slow/stale response for Task 1 arrives with old token 1
        window._handle_task_detail_loaded((stale_detail, stale_logs, "sample-project", "task_1", 1))

        # Invariant: Stale response MUST be dropped; Task 2 remains shown
        self.assertEqual(window.lbl_task_id.text(), "task_2")
        self.assertIn("Fresh log from task 2", window.log_text_edit.toPlainText())
        self.assertNotIn("Stale log from task 1", window.log_text_edit.toPlainText())

    def test_live_agent_session_and_error_summary_display(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        detail = {
            "state": {
                "id": "task_live_1",
                "project": "prod-proj",
                "status": "failed",
                "agent": "specialist-agent",
                "attempt": 3,
                "active_run_id": "run_998877",
                "started_at": "2026-11-04T15:00:00Z",
                "completed_at": "2026-11-04T15:02:30Z",
                "last_error_message": "Segmentation fault in test harness",
            },
            "workspace": {"worktree_path": "/var/run/virtuoso/worktrees/wt_1"},
        }
        logs = {
            "task_id": "task_live_1",
            "content": "=== Attempt 3 ===\nCrash encountered",
            "returned_lines": 2,
        }

        window._handle_task_detail_loaded((detail, logs, "prod-proj", "task_live_1", window._task_request_id))

        self.assertEqual(window.lbl_agent.text(), "specialist-agent")
        self.assertEqual(window.lbl_attempt.text(), "3")
        self.assertEqual(window.lbl_run_id.text(), "run_998877")
        self.assertIn("Segmentation fault", window.lbl_error.text())
        self.assertIn("/var/run/virtuoso/worktrees/wt_1", window.lbl_worktree.text())
        self.assertIn("Salt Okunur", window.lbl_session_mode.text())
        self.assertIn("PTY kapsam dışıdır", window.lbl_session_mode.text())

    def test_log_viewer_stdout_stderr_stream_filtering(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.current_task_logs = {
            "attempts": [
                {
                    "attempt": 1,
                    "agent": "codex",
                    "stdout": "Standard output text 123",
                    "stderr": "Standard error warning 456",
                }
            ],
            "content": "Combined content",
        }
        window.raw_logs_content = "Combined content"

        # 1. Filter STDOUT only (index 1)
        window.log_stream_combo.setCurrentIndex(1)
        window._filter_logs()
        self.assertIn("Standard output text 123", window.log_text_edit.toPlainText())
        self.assertNotIn("Standard error warning 456", window.log_text_edit.toPlainText())

        # 2. Filter STDERR only (index 2)
        window.log_stream_combo.setCurrentIndex(2)
        window._filter_logs()
        self.assertIn("Standard error warning 456", window.log_text_edit.toPlainText())
        self.assertNotIn("Standard output text 123", window.log_text_edit.toPlainText())

    def test_log_viewer_autoscroll_toggle(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        self.assertTrue(window.auto_scroll_checkbox.isChecked())

        window.raw_logs_content = "\n".join(f"Line {i}" for i in range(100))
        window._filter_logs()
        sb = window.log_text_edit.verticalScrollBar()
        # With auto-scroll on, scroll bar should be at max
        self.assertEqual(sb.value(), sb.maximum())

    def test_log_viewer_disconnect_and_reconnect_preserves_buffer(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.raw_logs_content = "Existing buffer line 1\nExisting buffer line 2"
        window.log_text_edit.setPlainText(window.raw_logs_content)

        # Simulate daemon disconnect
        window._handle_fetch_error("Socket connection refused", silent=True)
        self.assertIn("Disconnected", window.status_indicator.text())
        # Buffer must be preserved and not wiped out
        self.assertIn("Existing buffer line 1", window.log_text_edit.toPlainText())

        # Simulate reconnection
        window._handle_fetch_success(({"status": "ok"}, ["proj1"], []), silent=True)
        self.assertIn("Connected", window.status_indicator.text())
        self.assertIn("Existing buffer line 1", window.log_text_edit.toPlainText())


class TestDesktopGatewayM1b(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance()
        if cls.app is None:
            cls.app = QApplication(sys.argv[:1])

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.settings = Settings(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_config=default_agent_config_path(),
            plugin_root=self.root / "plugins",
            web_principal="operator:local",
        )
        self.auth_store = bootstrap_authorization_policy(
            web_principal_id="operator:local",
            telegram_user_id=0,
        )
        self.coordination = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
            authorization=AuthorizationService(self.auth_store),
        )
        self.app = create_app(settings=self.settings, service=self.coordination)
        self.mock_client = MagicMock(spec=DesktopApiClient)
        self.mock_client.is_uds = False
        self.mock_client.base_url = "http://127.0.0.1:8000"
        self.mock_client.socket_path = None

    def tearDown(self):
        self.temp_dir.cleanup()

    def endpoint(self, path: str, method: str = "GET"):
        for route in self.app.routes:
            if route.path == path and method in getattr(route, "methods", set()):
                return route.endpoint
        raise AssertionError(f"Route not found: {method} {path}")

    def test_project_dag_endpoint_with_tasks(self):
        project = ProjectStore.from_name(self.root / "projects", "proj-dag")
        project.initialize()
        task_store = TaskStore(project)

        # Create parent and child tasks
        task_store.create_task("# Parent Task", agent="codex", task_id="task_parent")
        task_store.create_task("# Child Task", agent="claude", task_id="task_child")
        # Link child to parent
        with task_store._task_lock("task_child", "link"):
            rec = task_store.get_task("task_child")
            rec.state.parent_task_id = "task_parent"
            from virtuoso.storage.filesystem import atomic_write_json
            atomic_write_json(rec.state_path, rec.state.to_dict())

        fn = self.endpoint("/projects/{project}/dag", "GET")
        dag = fn(project="proj-dag")

        self.assertEqual(dag["project"], "proj-dag")
        self.assertEqual(len(dag["nodes"]), 2)
        self.assertEqual(len(dag["edges"]), 1)
        self.assertEqual(dag["edges"][0]["prerequisite"], "task_parent")
        self.assertEqual(dag["edges"][0]["dependent"], "task_child")
        self.assertFalse(dag["has_cycle"])

    def test_project_dag_endpoint_authorization_denied(self):
        project = ProjectStore.from_name(self.root / "projects", "secret-proj")
        project.initialize()

        # Create mock coordination where require_capability denies access
        mock_coord = MagicMock(spec=CoordinationService)
        mock_coord.authorization = self.coordination.authorization
        mock_coord.get_project_dag.side_effect = AuthorizationDenied(
            "Access denied to project dag"
        )
        app = create_app(settings=self.settings, service=mock_coord)

        endpoint = None
        for route in app.routes:
            if route.path == "/projects/{project}/dag":
                endpoint = route.endpoint
                break

        with self.assertRaises(Exception) as ctx:
            endpoint(project="secret-proj")
        self.assertEqual(ctx.exception.status_code, 403)

    def test_secret_redaction_in_attempts_and_logs(self):
        project = ProjectStore.from_name(self.root / "projects", "redact-proj")
        project.initialize()
        task_store = TaskStore(project)
        task_store.create_task("# Sensitive Task", agent="codex", task_id="task_sec")

        task_store.record_attempt(
            "task_sec",
            1,
            {
                "attempt": 1,
                "agent": "codex",
                "started_at": "2026-11-04T12:00:00Z",
                "finished_at": "2026-11-04T12:00:10Z",
                "exit_code": 1,
                "stdout": "token: super_secret_xyz123\nDone",
                "stderr": "password: leaked_password_456\nError",
                "error_message": "api_key: confidential_key_789 failed",
            }
        )

        fn = self.endpoint("/tasks/{project}/{task_id}/logs", "GET")
        logs = fn(project="redact-proj", task_id="task_sec", tail=100)

        # 1. Redaction in bounded content
        content = logs["content"]
        self.assertNotIn("super_secret_xyz123", content)
        self.assertNotIn("leaked_password_456", content)

        # 2. Redaction inside structured attempts list
        attempts = logs.get("attempts", [])
        self.assertEqual(len(attempts), 1)
        att = attempts[0]
        self.assertNotIn("super_secret_xyz123", att["stdout"])
        self.assertNotIn("leaked_password_456", att["stderr"])
        self.assertNotIn("confidential_key_789", att["error_message"])

    def test_large_dag_and_log_responsiveness(self):
        project = ProjectStore.from_name(self.root / "projects", "large-proj")
        project.initialize()
        task_store = TaskStore(project)

        # Create 120 tasks to simulate a large DAG
        for i in range(120):
            task_store.create_task(f"# Task {i}", agent="codex", task_id=f"large_task_{i:03d}")

        dag = self.coordination.get_project_dag("large-proj")
        self.assertEqual(len(dag["nodes"]), 120)
        self.assertFalse(dag["has_cycle"])

        # Render on PySide6 DAG panel
        panel = DagPanel()
        self.addCleanup(dispose_widget, panel)
        panel.set_graph_data(dag)
        self.assertEqual(len(panel.node_items), 120)
        self.assertIn("120 düğüm", panel.lbl_stats.text())

    def test_review_decision_security_and_negative_states(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)

        negative_statuses = [
            "succeeded",
            "completed",
            "failed",
            "running",
            "queued",
            "cancelled",
            "blocked",
            "retry_wait",
        ]
        for st in negative_statuses:
            detail = {
                "state": {
                    "id": f"task_{st}",
                    "project": "test-proj",
                    "status": st,
                    "agent": "codex",
                }
            }
            window._handle_task_detail_loaded(
                (detail, {"content": "", "returned_lines": 0}, "test-proj", f"task_{st}", window._task_request_id)
            )
            self.assertFalse(
                window.btn_accept.isEnabled(),
                f"btn_accept must be disabled for negative status: {st}",
            )
            self.assertFalse(
                window.btn_rework.isEnabled(),
                f"btn_rework must be disabled for negative status: {st}",
            )
            self.assertFalse(
                window.btn_reject.isEnabled(),
                f"btn_reject must be disabled for negative status: {st}",
            )

        # Positive case: Only review_pending enables review action buttons
        review_detail = {
            "state": {
                "id": "task_review",
                "project": "test-proj",
                "status": "review_pending",
                "agent": "codex",
            }
        }
        window._handle_task_detail_loaded(
            (review_detail, {"content": "", "returned_lines": 0}, "test-proj", "task_review", window._task_request_id)
        )
        self.assertTrue(window.btn_accept.isEnabled())
        self.assertTrue(window.btn_rework.isEnabled())
        self.assertTrue(window.btn_reject.isEnabled())

    def test_bounded_attempt_logs_multi_attempt_memory_safety(self):
        import json
        project = ProjectStore.from_name(self.root / "projects", "multi-attempt-proj")
        project.initialize()
        task_store = TaskStore(project)
        task_store.create_task("# Multi Attempt Task", agent="codex", task_id="task_multi")

        # Record 5 attempts with large stdout and stderr (each 1000 lines, ~100KB each)
        for att_i in range(1, 6):
            stdout_lines = "\n".join([f"Attempt {att_i} stdout line {j:04d}" for j in range(1000)])
            stderr_lines = "\n".join([f"Attempt {att_i} stderr line {j:04d}" for j in range(500)])
            long_error_msg = f"Err attempt {att_i}: " + ("x" * 6000)
            task_store.record_attempt(
                "task_multi",
                att_i,
                {
                    "attempt": att_i,
                    "agent": f"agent_{att_i}",
                    "started_at": f"2026-11-04T10:{att_i:02d}:00Z",
                    "finished_at": f"2026-11-04T10:{att_i:02d}:30Z",
                    "exit_code": 1 if att_i < 5 else 0,
                    "stdout": stdout_lines,
                    "stderr": stderr_lines,
                    "error_message": long_error_msg,
                    "workspace": "/tmp/workspace/" + ("w" * 500),
                },
            )

        # Fetch logs with bounded tail = 50
        logs = self.coordination.get_task_logs("multi-attempt-proj", "task_multi", tail=50)

        # 1. Total lines correctly tracks the sum of all lines across attempts
        self.assertGreater(logs["total_lines"], 7500)
        # 2. Returned lines bounded to <= 50
        self.assertLessEqual(logs["returned_lines"], 50)
        self.assertEqual(logs["attempts_count"], 5)

        # 3. Attempts list is bounded: only attempts intersecting the tail are included
        attempts = logs["attempts"]
        self.assertLessEqual(len(attempts), 2)  # 50 lines only touch attempt 5

        # 4. Stream lines inside each attempt are strictly bounded by tail
        total_att_stdout_lines = sum(len(a["stdout"].splitlines()) for a in attempts if a["stdout"])
        total_att_stderr_lines = sum(len(a["stderr"].splitlines()) for a in attempts if a["stderr"])
        self.assertLessEqual(total_att_stdout_lines, 50)
        self.assertLessEqual(total_att_stderr_lines, 50)

        # 5. Metadata fields are strictly bounded (not returning 6000-char error_message)
        for a in attempts:
            if a.get("error_message"):
                self.assertLessEqual(len(a["error_message"]), 1000)
            if a.get("workspace"):
                self.assertLessEqual(len(a["workspace"]), 256)

        # 6. Response payload size is compact (< 25 KB), never megabytes!
        payload_bytes = len(json.dumps(logs).encode("utf-8"))
        self.assertLess(payload_bytes, 25_000)

    def test_ui_dag_error_visibility_on_forbidden_or_failure(self):
        panel = DagPanel()
        self.addCleanup(dispose_widget, panel)

        # 1. Successful empty plan displays normal empty plan message
        panel.set_graph_data({"nodes": [], "edges": [], "empty": True})
        self.assertEqual(panel.lbl_stats.text(), "(0 düğüm)")
        self.assertTrue(panel.warning_banner.isHidden())

        # 2. Authorization error (403 Forbidden) must display error banner and canvas error text
        err_msg = "Yetki Hatası (403): DAG görüntüleme yetkiniz yok (Erişim reddedildi)"
        panel.set_graph_data({"error": err_msg, "status_code": 403, "nodes": [], "edges": []})

        self.assertEqual(panel.lbl_stats.text(), "(Hata)")
        self.assertFalse(panel.warning_banner.isHidden())
        self.assertIn("Yetki Hatası (403)", panel.warning_banner.text())

        # Verify graphics scene contains error text and NOT the misleading empty plan text
        scene_texts = [item.text() for item in panel.scene.items() if hasattr(item, "text")]
        has_error_text = any("Bağımlılık grafiği yüklenemedi" in t and "403" in t for t in scene_texts)
        self.assertTrue(has_error_text, f"Scene texts should contain error info: {scene_texts}")
        has_misleading_empty = any("tanımlı bir görev bağımlılık grafiği bulunmuyor" in t for t in scene_texts)
        self.assertFalse(has_misleading_empty, "Error state must NOT display misleading empty plan message!")

        # 3. Integration with VirtuosoMainWindow async fetch error handling
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        self.mock_client.get_project_dag.side_effect = ApiError(403, "Erişim reddedildi")
        self.mock_client.list_projects.return_value = ["secret-proj"]
        self.mock_client.list_tasks.return_value = []
        self.mock_client.health.return_value = {"status": "ok"}
        window.selected_project = "secret-proj"

        # Invoke fetch directly
        window._handle_fetch_success(
            (
                {"status": "ok"},
                ["secret-proj"],
                [],
                {"error": "Yetki Hatası (403): DAG görüntüleme yetkiniz yok (Erişim reddedildi)", "status_code": 403, "nodes": [], "edges": []},
                window._refresh_generation,
            ),
            silent=True,
        )

        self.assertEqual(window.dag_panel.lbl_stats.text(), "(Hata)")
        self.assertFalse(window.dag_panel.warning_banner.isHidden())
        self.assertIn("Yetki Hatası (403)", window.dag_panel.warning_banner.text())
        self.assertIn("Yetki Hatası (403)", window.status_bar.currentMessage())


if __name__ == "__main__":
    unittest.main()
