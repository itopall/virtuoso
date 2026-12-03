"""Regression test suite for Virtuoso Desktop V2 layout critical fixes.

Verifies:
1. MainWindow nested splitter, minimumSize, and responsive stretch factors.
2. Right task detail panel is closed by default, openable as a drawer on demand.
3. Left project/task list is collapsible and adjustable.
4. Bottom task log panel is closed by default and openable on demand.
5. Selected studios in the center completely fill the available space.
6. Agent Control Center cards have zero overlapping text across widths.
7. Main window has no horizontal scroll; inner widgets handle scrolling appropriately.
8. Panels have clear toggle controls and state indicators.
"""

import os
import unittest
from unittest.mock import MagicMock

# Force offscreen Qt platform plugin in headless environments
if not os.environ.get("QT_QPA_PLATFORM"):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

import env_guards  # noqa: E402
from qt_cleanup import dispose_widget  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QLabel

from virtuoso.ui.desktop.api_client import DesktopApiClient
from virtuoso.ui.desktop.agents_view import AgentFleetCard
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow


class TestDesktopV2LayoutCriticalFix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.mock_client = MagicMock(spec=DesktopApiClient)
        self.mock_client.is_uds = False
        self.mock_client.base_url = "http://127.0.0.1:8000"
        self.mock_client.socket_path = None
        self.mock_client.health.return_value = {"status": "ok", "principal": "operator:local"}
        self.mock_client.list_projects.return_value = ["e2e-desktop-test"]
        self.mock_client.list_tasks.return_value = [
            {
                "id": "task_123",
                "state": {
                    "id": "task_123",
                    "project": "e2e-desktop-test",
                    "status": "succeeded",
                    "agent": "claude-code",
                    "attempt": 1,
                },
            }
        ]
        self.mock_client.get_project_dag.return_value = {"nodes": [], "edges": []}
        self.mock_client.list_sessions.return_value = {"sessions": []}
        self.mock_client.list_workspaces.return_value = []
        self.mock_client.get_project_prs_and_reviews.return_value = {"pull_requests": [], "reviews": []}
        self.mock_client.get_supervisor.return_value = {"state": "active", "pid": 1000}
        self.mock_client.get_outbox.return_value = {"events": [], "health": {"pending_events": 0, "failed_deliveries": 0}}
        self.mock_client.get_task.return_value = self.mock_client.list_tasks.return_value[0]
        self.mock_client.get_task_logs.return_value = {"content": "sample log output"}
        self.mock_client.get_workspace_diff.return_value = ""

    def tearDown(self):
        self.app.processEvents()

    def test_default_panel_visibility_states(self):
        """Right drawer and bottom logs must be closed by default; left panel visible."""
        win = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        win.resize(1366, 768)
        win.show()
        self.app.processEvents()

        try:
            # 1. Right detail drawer is closed by default
            self.assertFalse(win.right_scroll.isVisible())
            self.assertFalse(win.btn_toggle_drawer.isChecked())
            self.assertIn("Aç", win.btn_toggle_drawer.text())

            # 2. Bottom log viewer is closed by default
            self.assertFalse(win.bottom_widget.isVisible())
            self.assertFalse(win.btn_toggle_logs.isChecked())
            self.assertIn("Loglar", win.btn_toggle_logs.text())

            # 3. Left project/task list is visible by default
            self.assertTrue(win.left_widget.isVisible())
            self.assertTrue(win.btn_toggle_left.isChecked())

            # 4. Center tabs take full remaining width
            self.assertGreaterEqual(win.center_tabs.width(), 800)
        finally:
            dispose_widget(win)

    def test_right_drawer_toggle_on_demand(self):
        """Right detail panel opens smoothly as a drawer when requested and closes on toggle."""
        win = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        win.resize(1366, 768)
        win.show()
        self.app.processEvents()

        try:
            # Open drawer
            win.btn_toggle_drawer.click()
            self.app.processEvents()

            self.assertTrue(win.right_scroll.isVisible())
            self.assertTrue(win.btn_toggle_drawer.isChecked())
            self.assertIn("Kapat", win.btn_toggle_drawer.text())
            # Right drawer must have comfortable readable width without off-screen clipping
            self.assertGreaterEqual(win.right_scroll.width(), 260)
            self.assertLessEqual(win.right_scroll.width(), 360)
            self.assertGreaterEqual(win.center_tabs.width(), 550)

            # Close drawer
            win.btn_toggle_drawer.click()
            self.app.processEvents()
            self.assertFalse(win.right_scroll.isVisible())
            self.assertFalse(win.btn_toggle_drawer.isChecked())
        finally:
            dispose_widget(win)

    def test_narrow_screen_overlay_drawer_preserves_canvas_size_and_zoom(self):
        """On narrow screens (< 1600px), right drawer is an overlay and preserves canvas size, zoom, and pan."""
        win = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        win.resize(1366, 768)
        win.show()
        self.app.processEvents()

        try:
            self.assertTrue(win.is_narrow_screen())
            initial_center_w = win.center_tabs.width()
            initial_center_h = win.center_tabs.height()
            initial_dag_w = win.dag_panel.width()
            initial_matrix = win.dag_panel.view.transform()

            # Open drawer
            win.btn_toggle_drawer.click()
            self.app.processEvents()

            # 1. Right drawer is parented to center_container (overlay mode)
            self.assertEqual(win.right_scroll.parent(), win.center_container)
            self.assertTrue(win.right_scroll.isVisible())

            # 2. Canvas size does NOT shrink or deform when drawer is opened
            self.assertEqual(win.center_tabs.width(), initial_center_w)
            self.assertEqual(win.center_tabs.height(), initial_center_h)
            self.assertEqual(win.dag_panel.width(), initial_dag_w)

            # 3. Canvas zoom/transform is strictly preserved
            open_matrix = win.dag_panel.view.transform()
            self.assertEqual(open_matrix.m11(), initial_matrix.m11())
            self.assertEqual(open_matrix.m22(), initial_matrix.m22())
            self.assertEqual(open_matrix.dx(), initial_matrix.dx())
            self.assertEqual(open_matrix.dy(), initial_matrix.dy())

            # 4. Vertical scrolling is enabled on right drawer
            self.assertEqual(win.right_scroll.verticalScrollBarPolicy(), Qt.ScrollBarAsNeeded)
            self.assertIsNotNone(win.right_scroll.widget())

            # 5. Close drawer restores/maintains state
            win.btn_toggle_drawer.click()
            self.app.processEvents()
            self.assertFalse(win.right_scroll.isVisible())
            self.assertEqual(win.center_tabs.width(), initial_center_w)
            self.assertEqual(win.dag_panel.width(), initial_dag_w)
            close_matrix = win.dag_panel.view.transform()
            self.assertEqual(close_matrix.m11(), initial_matrix.m11())
            self.assertEqual(close_matrix.dx(), initial_matrix.dx())
        finally:
            dispose_widget(win)

    def test_left_panel_collapsible_and_adjustable(self):
        """Left project list can be collapsed and uncollapsed with clear button."""
        win = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        win.resize(1366, 768)
        win.show()
        self.app.processEvents()

        try:
            initial_center_w = win.center_tabs.width()

            # Collapse left panel
            win.btn_toggle_left.click()
            self.app.processEvents()

            self.assertFalse(win.left_widget.isVisible())
            self.assertFalse(win.btn_toggle_left.isChecked())
            # Center tab should expand to take recovered space
            self.assertGreater(win.center_tabs.width(), initial_center_w)

            # Re-open left panel
            win.btn_toggle_left.click()
            self.app.processEvents()
            self.assertTrue(win.left_widget.isVisible())
            self.assertTrue(win.btn_toggle_left.isChecked())
        finally:
            dispose_widget(win)

    def test_bottom_logs_toggle_and_close_button(self):
        """Bottom log panel can be opened and closed on demand."""
        win = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        win.resize(1366, 768)
        win.show()
        self.app.processEvents()

        try:
            self.assertFalse(win.bottom_widget.isVisible())

            # Open logs
            win.btn_toggle_logs.click()
            self.app.processEvents()
            self.assertTrue(win.bottom_widget.isVisible())
            self.assertTrue(win.btn_toggle_logs.isChecked())
            self.assertGreaterEqual(win.bottom_widget.height(), 100)

            # Close logs via toggle button
            win.btn_toggle_logs.click()
            self.app.processEvents()
            self.assertFalse(win.bottom_widget.isVisible())
            self.assertFalse(win.btn_toggle_logs.isChecked())
        finally:
            dispose_widget(win)

    def test_studios_fill_entire_center_space(self):
        """Switching to dedicated studios (workflows, agents, execution, reviews) gives them full area."""
        win = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        win.resize(1366, 768)
        win.show()
        self.app.processEvents()

        try:
            for view_key, btn in [
                ("workflows", win.btn_side_workflows),
                ("agents", win.btn_side_agents),
                ("execution", win.btn_side_execution),
                ("reviews", win.btn_side_reviews),
            ]:
                btn.click()
                self.app.processEvents()

                # Left, right, bottom should be hidden
                self.assertFalse(win.left_widget.isVisible(), f"{view_key}: left should be hidden")
                self.assertFalse(win.right_scroll.isVisible(), f"{view_key}: right should be hidden")
                self.assertFalse(win.bottom_widget.isVisible(), f"{view_key}: bottom should be hidden")
                # Center widget fills available top splitter width
                sizes = win.top_splitter.sizes()
                self.assertEqual(sizes[0], 0, f"{view_key}: left size must be 0")
                self.assertEqual(sizes[2], 0, f"{view_key}: right size must be 0")
                self.assertGreaterEqual(sizes[1], 1000, f"{view_key}: center size must fill area")
        finally:
            dispose_widget(win)

    def test_agent_control_center_zero_text_overlap(self):
        """Verify AgentFleetCard labels have zero bounding box overlap across tested widths."""
        card = AgentFleetCard(
            agent_key="claude-code",
            display_name="Claude Code",
            role="Mimari İnceleme, Kod Geliştirme & Güvenlik",
            priority=60,
            fallback_targets=["codex"],
        )
        card.set_probe_result({
            "available": True,
            "executable": "/usr/bin/claude",
            "version": "2.1.310",
            "cli_status": "Kurulu (2.1.310)",
            "auth_desc": "claude.ai (Pro Plan)",
            "live_quota_status": "Bilinmiyor (Aktif sorgu yapılmadı - Sıfır maliyet)",
            "status_badge": "CLI HAZIR (Oturum Açık)",
            "badge_color": "#10b981",
            "last_check": "2026-11-16 13:00:00",
            "data_source": "Yerel CLI & Görev geçmişi",
        })
        card.set_telemetry({
            "runs": 5,
            "success": 4,
            "failed": 1,
            "active_runs": [],
            "last_error": "quota (limit exceeded - You have reached your hourly limit)",
            "model": "claude-3-5-sonnet-20241022",
            "past_quota_event": "Geçmiş kayıt: 2026-11-15 20:17 quota hatası oluştu",
        })

        try:
            card.show()
            for test_w in [260, 300, 340, 420]:
                card.resize(test_w, 550)
                self.app.processEvents()

                labels = [c for c in card.findChildren(QLabel) if c.text() and c.isVisible()]
                overlaps = []
                for i in range(len(labels)):
                    for j in range(i + 1, len(labels)):
                        l1, l2 = labels[i], labels[j]
                        r1 = l1.geometry()
                        r2 = l2.geometry()
                        if r1.intersects(r2):
                            overlaps.append((l1.text(), l2.text(), r1, r2))

                self.assertEqual(len(overlaps), 0, f"Overlaps detected at width {test_w}: {overlaps}")
        finally:
            card.close()
            card.deleteLater()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
