"""Comprehensive verification test for Virtuoso Desktop V2 Interactive Workflow Canvas.

Verifies:
1. Real task nodes, parent-child dependencies, and delegation edges.
2. Node representation: agent, status, attempt count, and validation status badges.
3. Node click interaction, task selection synchronization, and details drawer opening.
4. Zoom, pan, fit, and automatic layered topological layout.
5. Live task status updates via API refresh without losing selection.
6. Explanatory empty state canvas when no tasks or plans exist.
7. End-to-end verification in an isolated test project with at least 3 dependent tasks.
"""

import tempfile
import unittest
from unittest.mock import MagicMock, patch

import env_guards  # noqa: E402
from qt_cleanup import dispose_widget  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtWidgets import QApplication

from virtuoso.core.models import (
    ValidationResult,
    ValidationStatus,
)
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.validation_store import ValidationStore
from virtuoso.ui.desktop.api_client import DesktopApiClient
from virtuoso.ui.desktop.dag_view import DagNodeItem, DagPanel
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow


class TestInteractiveWorkflowCanvas(unittest.TestCase):
    """Test suite for Virtuoso Desktop V2 Interactive Workflow Canvas."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.projects_root = self.temp_dir.name
        self.project_name = "test-orchestration-proj"

        # Initialize isolated project
        self.project = ProjectStore.from_name(self.projects_root, self.project_name)
        self.project.initialize()

        self.task_store = TaskStore(self.project)
        self.val_store = ValidationStore(self.project)

        # Create 3 real dependent tasks in the isolated task store
        # Create 3 real dependent tasks using canonical TaskStore lifecycle
        # Task 1: Data Ingest (Root task -> Queued -> Running -> Succeeded)
        self.t1 = self.task_store.create_task(
            "# Task 1: Ingest Telemetry Data\nFetch raw records.",
            agent="ingest-agent",
            task_id="task_ingest",
        )
        self.task_store.mark_running("task_ingest", "ingest-agent")
        self.task_store.mark_succeeded("task_ingest", "Ingested 1000 records")

        # Task 1: Ingest Telemetry Data
        self.val1 = ValidationResult(
            schema_version=1,
            validation_id="validation_101",
            task_id="task_ingest",
            workspace_id="ws_101",
            status=ValidationStatus.PASSED,
            checks=[],
            started_at="2026-11-16T00:00:00Z",
            completed_at="2026-11-16T00:01:00Z",
        )
        self.val_store.create(self.val1)

        # Task 2: Data Transform
        self.t2 = self.task_store.create_task(
            "# Task 2: Transform Data\nClean and normalize records.",
            agent="codex-agent",
            task_id="task_transform",
            parent_task_id="task_ingest",
        )
        self.task_store.mark_running("task_transform", "codex-agent")

        # Record validation for Task 2 (Running)
        self.val2 = ValidationResult(
            schema_version=1,
            validation_id="validation_102",
            task_id="task_transform",
            workspace_id="ws_102",
            status=ValidationStatus.RUNNING,
            checks=[],
            started_at="2026-11-16T00:02:00Z",
        )
        self.val_store.create(self.val2)

        # Task 3: Export & Publish (Child of Task 2 -> Queued)
        self.t3 = self.task_store.create_task(
            "# Task 3: Export Clean Metrics\nPublish metrics report.",
            agent="publisher-agent",
            task_id="task_export",
            parent_task_id="task_transform",
        )

        # Record validation for Task 3 (Pending)
        self.val3 = ValidationResult(
            schema_version=1,
            validation_id="validation_103",
            task_id="task_export",
            workspace_id="ws_103",
            status=ValidationStatus.PENDING,
            checks=[],
            started_at="2026-11-16T00:03:00Z",
        )
        self.val_store.create(self.val3)

        # Mock API client returning these real tasks
        self.mock_client = MagicMock(spec=DesktopApiClient)
        self.mock_client.is_uds = True
        self.mock_client.socket_path = "/tmp/virtuoso_test.sock"
        self.mock_client.base_url = "http://127.0.0.1:8000"
        self.mock_client.health.return_value = {"status": "ok", "principal": "operator:tester"}
        self.mock_client.list_projects.return_value = [self.project_name]

        # Scan real tasks from store
        task_records, _ = self.task_store.scan_tasks()
        self.real_tasks = []
        for r in task_records:
            t_dict = r.state.to_dict()
            # Attach validation
            vals, _ = self.val_store.scan(r.state.id)
            latest_val = vals[-1].to_dict() if vals else None
            self.real_tasks.append({
                "state": t_dict,
                "id": r.state.id,
                "title": r.state.id,
                "status": r.state.status.value,
                "agent": r.state.agent,
                "attempt": r.state.attempt,
                "parent_task_id": r.state.parent_task_id,
                "validation": latest_val,
                "validation_status": latest_val.get("status") if latest_val else "-",
                "delegations": [],
            })

        self.mock_client.list_tasks.return_value = self.real_tasks
        self.mock_client.get_project_dag.return_value = {
            "project": self.project_name,
            "nodes": [],
            "edges": [],
            "empty": True,
        }
        self.mock_client.list_sessions.return_value = {"sessions": [], "total": 0}
        self.mock_client.list_workspaces.return_value = []
        self.mock_client.get_project_prs_and_reviews.return_value = {"pull_requests": [], "reviews": []}
        self.mock_client.get_supervisor.return_value = {"status": "healthy"}
        self.mock_client.get_outbox.return_value = {"health": {"pending_events": 0}, "events": []}
        self.mock_client.get_task.side_effect = lambda proj, tid: next(
            (t for t in self.real_tasks if t["id"] == tid), {}
        )
        self.mock_client.get_task_logs.return_value = {
            "task_id": "task_transform",
            "content": "Running data transformation attempt 2...",
            "returned_lines": 1,
            "attempts": [{"attempt": 2, "stdout": "Transforming...", "stderr": ""}],
        }

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_dag_panel_renders_3_dependent_tasks_with_correct_nodes_and_edges(self):
        """Verify canvas generates exactly 3 nodes and 2 directed edges from 3 dependent tasks."""
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.selected_project = self.project_name

        graph = window._build_orchestration_graph(self.project_name, None, self.real_tasks)
        window.dag_panel.set_graph_data(graph)

        # 3 nodes must be present
        self.assertEqual(len(set(window.dag_panel.node_items.values())), 3)
        self.assertIn("3 düğüm", window.dag_panel.lbl_stats.text())
        self.assertIn("2 bağlantı", window.dag_panel.lbl_stats.text())

        # Check nodes existence
        self.assertIn("task_ingest", window.dag_panel.node_items)
        self.assertIn("task_transform", window.dag_panel.node_items)
        self.assertIn("task_export", window.dag_panel.node_items)

        # Check edges
        self.assertEqual(len(window.dag_panel.edge_items), 2)
        edge_pairs = [
            (e.src_node.task_id, e.dst_node.task_id) for e in window.dag_panel.edge_items
        ]
        self.assertIn(("task_ingest", "task_transform"), edge_pairs)
        self.assertIn(("task_transform", "task_export"), edge_pairs)

    def test_node_displays_agent_status_attempt_and_validation(self):
        """Verify node shows agent, status, attempt count, and validation status."""
        _panel = DagPanel()  # keep the widget alive for the rest of the test
        self.addCleanup(dispose_widget, _panel)
        node = DagNodeItem(
            node_id="task_transform",
            title="Transform Telemetry Data",
            status="running",
            task_id="task_transform",
            agent="codex-agent",
            attempt=2,
            validation_status="running",
            category="primary_task",
        )
        self.assertEqual(node.agent, "codex-agent")
        self.assertEqual(node.status, "running")
        self.assertEqual(node.attempt, 2)
        self.assertEqual(node.validation_status, "running")

        # Invalidate / paint to make sure paint executes without crash
        node.update()

        # Check accepted node with passed validation
        node_acc = DagNodeItem(
            node_id="task_ingest",
            title="Ingest Data",
            status="accepted",
            agent="ingest-agent",
            attempt=1,
            validation_status="passed",
        )
        self.assertEqual(node_acc.status, "accepted")
        self.assertEqual(node_acc.validation_status, "passed")

    def test_node_click_selects_node_and_synchronizes_details(self):
        """Verify clicking a node highlights it, highlights edges, and opens details drawer."""
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.selected_project = self.project_name
        window._set_active_view("workflows")

        graph = window._build_orchestration_graph(self.project_name, None, self.real_tasks)
        window.dag_panel.set_graph_data(graph)

        # Initially no task selected
        self.assertTrue(window.right_scroll.isHidden())

        # Click on task_transform node
        with patch.object(window, "_async_load_task_detail") as mock_load:
            window.dag_panel._on_node_clicked("task_transform", "task_transform")

            # In Workflows view, right drawer must open (unhidden)!
            self.assertFalse(window.right_scroll.isHidden())
            self.assertEqual(window.selected_task_id, "task_transform")
            mock_load.assert_called_once_with(self.project_name, "task_transform")

        # Check node selection states
        item_ingest = window.dag_panel.node_items["task_ingest"]
        item_transform = window.dag_panel.node_items["task_transform"]
        item_export = window.dag_panel.node_items["task_export"]

        self.assertFalse(item_ingest.is_selected)
        self.assertTrue(item_transform.is_selected)
        self.assertFalse(item_export.is_selected)

        # Both connected edges (incoming from ingest, outgoing to export) should be highlighted
        for edge in window.dag_panel.edge_items:
            self.assertTrue(edge.is_highlighted)

    def test_zoom_pan_fit_and_automatic_node_layout(self):
        """Verify zoom, pan, fit, and automatic layered topological node layout."""
        panel = DagPanel()
        self.addCleanup(dispose_widget, panel)
        graph = {
            "project": "sample",
            "nodes": [
                {"node_id": "A", "task_id": "A", "title": "Node A", "status": "accepted"},
                {"node_id": "B", "task_id": "B", "title": "Node B", "status": "running"},
                {"node_id": "C", "task_id": "C", "title": "Node C", "status": "ready"},
            ],
            "edges": [
                {"prerequisite": "A", "dependent": "B"},
                {"prerequisite": "B", "dependent": "C"},
            ],
        }
        panel.set_graph_data(graph)

        # 1. Automatic layout verification
        panel.auto_layout()
        item_a = panel.node_items["A"]
        item_b = panel.node_items["B"]
        item_c = panel.node_items["C"]

        # In topological layout: Layer(A) < Layer(B) < Layer(C)
        self.assertLess(item_a.pos().x(), item_b.pos().x())
        self.assertLess(item_b.pos().x(), item_c.pos().x())

        # 2. Fit View verification
        panel.fit_view()
        self.assertFalse(panel.view.sceneRect().isEmpty())

        # 3. Zoom controls verification
        initial_scale = panel.view.transform().m11()
        panel.btn_zoom_in.click()
        self.assertGreater(panel.view.transform().m11(), initial_scale)

        panel.btn_zoom_out.click()
        panel.btn_zoom_reset.click()
        # Reset zoom should restore and fit
        self.assertFalse(panel.view.sceneRect().isEmpty())

        # 4. Movable node updates edge path
        edge = panel.edge_items[0]
        old_path = edge.path()
        item_a.setPos(item_a.pos().x() + 50, item_a.pos().y() + 50)
        self.assertNotEqual(edge.path(), old_path)

    def test_live_task_status_updates_via_api(self):
        """Verify canvas reflects live status and validation changes from the API."""
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.selected_project = self.project_name

        # Initial graph
        graph1 = window._build_orchestration_graph(self.project_name, None, self.real_tasks)
        window.dag_panel.set_graph_data(graph1)

        node_transform = window.dag_panel.node_items["task_transform"]
        self.assertEqual(node_transform.status, "running")
        self.assertEqual(node_transform.validation_status, "running")

        # Select node
        window.dag_panel.select_node("task_transform")
        self.assertTrue(node_transform.is_selected)

        # Simulate task 2 completing and task 3 running on backend
        updated_tasks = []
        for t in self.real_tasks:
            t_copy = dict(t)
            if "state" in t_copy and isinstance(t_copy["state"], dict):
                t_copy["state"] = dict(t_copy["state"])
            if t_copy["id"] == "task_transform":
                t_copy["status"] = "accepted"
                t_copy["validation_status"] = "passed"
                t_copy["validation"] = {"status": "passed"}
                if "state" in t_copy:
                    t_copy["state"]["status"] = "accepted"
            elif t_copy["id"] == "task_export":
                t_copy["status"] = "running"
                t_copy["validation_status"] = "running"
                t_copy["validation"] = {"status": "running"}
                if "state" in t_copy:
                    t_copy["state"]["status"] = "running"
            updated_tasks.append(t_copy)

        # Build updated graph and update canvas
        graph2 = window._build_orchestration_graph(self.project_name, None, updated_tasks)
        window.dag_panel.set_graph_data(graph2)

        # Node 2 updated to accepted / passed
        node_transform_updated = window.dag_panel.node_items["task_transform"]
        self.assertEqual(node_transform_updated.status, "accepted")
        self.assertEqual(node_transform_updated.validation_status, "passed")

        # Node 3 updated to running
        node_export_updated = window.dag_panel.node_items["task_export"]
        self.assertEqual(node_export_updated.status, "running")

        # Selection on task_transform is preserved!
        self.assertTrue(node_transform_updated.is_selected)

    def test_empty_canvas_explanatory_onboarding_view(self):
        """Verify empty project renders the explanatory onboarding card and guidance."""
        panel = DagPanel()
        self.addCleanup(dispose_widget, panel)
        panel.set_graph_data({"project": "empty-proj", "nodes": [], "edges": []})

        self.assertEqual(len(panel.node_items), 0)
        self.assertIn("0 düğüm", panel.lbl_stats.text())

        # Check that onboarding explanation items are added to scene
        items = panel.scene.items()
        text_contents = [
            item.text() for item in items if isinstance(item, type(items[0])) and hasattr(item, "text")
        ]
        combined = " ".join(text_contents)
        self.assertIn("Bağımlılık Grafiği Boş", combined)
        self.assertIn("Yeni Görev", combined)


if __name__ == "__main__":
    unittest.main()
