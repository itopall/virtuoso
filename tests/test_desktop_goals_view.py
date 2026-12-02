"""Desktop goals & plans view (#88 P1-3): read-only goal list and plan summary."""

import os
import sys
import unittest
from unittest.mock import MagicMock

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import env_guards  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from qt_cleanup import dispose_widget, drain_workers  # noqa: E402
from virtuoso.ui.desktop.api_client import ApiError, DesktopApiClient  # noqa: E402
from virtuoso.ui.desktop.goals_view import GoalsView  # noqa: E402
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow  # noqa: E402

SECRET = "ghp_" + "G" * 36


def summary(goal_id="goal_1", **overrides):
    value = {
        "goal_id": goal_id,
        "project": "demo",
        "title": "<b>Ship feature</b>",
        "objective": f"Build it {SECRET}",
        "status": "active",
        "revision": 2,
        "issue_count": 1,
        "proposals": [
            {"plan_id": "plan_old", "planner": "fake", "status": "generated", "decision": "approved",
             "summary": "Old plan", "confidence": 0.5, "node_count": 2, "edge_count": 1,
             "warnings": [], "failure_reason": None},
            {"plan_id": "plan_new", "planner": "fake", "status": "failed", "decision": None,
             "summary": "New plan", "confidence": 0.9, "node_count": 0, "edge_count": 0,
             "warnings": ["thin"], "failure_reason": SECRET},
        ],
        "versions": [
            {"version_id": "ver_1", "version": 1, "summary": "First", "execution_status": "active",
             "policy_stale": True, "failure_reason": None, "node_count": 3,
             "nodes": [
                 {"node_key": "a", "title": "Design", "derived_status": "accepted", "task_id": "task_a", "depends_on": []},
                 {"node_key": "b", "title": "Build", "derived_status": "ready", "task_id": None, "depends_on": ["a"]},
             ]},
        ],
        "comparisons": [
            {"comparison_id": "cmp_1", "from_version": "ver_1", "to_proposal_id": "plan_new", "impact": "high",
             "added_nodes": 1, "removed_nodes": 2, "modified_nodes": 3, "added_edges": 4, "removed_edges": 5,
             "capability_changes": 6, "accepted_node_changes": 7},
        ],
        "replan_requests": [
            {"request_id": "req_1", "source_plan_version": "ver_1", "requested_by": "operator:local",
             "reason": f"scope {SECRET}", "created_at": "2026-12-01T00:00:00Z"},
        ],
    }
    value.update(overrides)
    return value


class GoalsViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.client = MagicMock(spec=DesktopApiClient)
        self.client.list_goals.return_value = {
            "goals": [
                {"goal_id": "goal_1", "title": "Ship feature", "status": "active", "updated_at": "2026-12-02"},
                {"goal_id": "goal_2", "title": f"Other {SECRET}", "status": "open", "updated_at": "2026-12-01"},
            ],
            "truncated": False,
        }
        self.client.get_goal_summary.side_effect = lambda project, goal_id: summary(goal_id)
        self.view = GoalsView(self.client)

    def tearDown(self):
        dispose_widget(self.view)

    def _select(self, row):
        self.view.goal_list.setCurrentItem(self.view.goal_list.topLevelItem(row))
        drain_workers()

    def test_no_project_disables_refresh_and_loads_nothing(self):
        self.assertFalse(self.view.btn_refresh.isEnabled())
        self.view.refresh()
        self.view.set_project(None)
        drain_workers()
        self.client.list_goals.assert_not_called()
        self.assertIn("proje seçin", self.view.lbl_status.text())

    def test_lists_goals_and_shows_selected_summary_as_plain_redacted_text(self):
        self.view.set_project("demo")
        drain_workers()
        self.client.list_goals.assert_called_once_with("demo")
        self.assertTrue(self.view.btn_refresh.isEnabled())
        self.assertEqual(self.view.goal_list.topLevelItemCount(), 2)
        self.assertEqual(self.view.goal_list.topLevelItem(0).text(1), "Aktif")
        self.assertNotIn(SECRET, self.view.goal_list.topLevelItem(1).text(0))
        self.assertEqual(self.view.lbl_status.text(), "2 hedef.")

        self._select(0)
        self.client.get_goal_summary.assert_called_once_with("demo", "goal_1")
        self.assertEqual(self.view.lbl_goal_header.textFormat(), Qt.PlainText)
        self.assertEqual(self.view.lbl_goal_header.text(), "<b>Ship feature</b>")
        self.assertIn("Revizyon: 2", self.view.lbl_goal_meta.text())
        self.assertIn("Okunamayan kayıt: 1", self.view.lbl_goal_meta.text())
        self.assertTrue(self.view.txt_objective.isReadOnly())
        self.assertNotIn(SECRET, self.view.txt_objective.toPlainText())

        proposals = self.view.proposals_table
        self.assertEqual(proposals.rowCount(), 2)
        # Newest proposal first.
        self.assertEqual(proposals.item(0, 0).text(), "plan_new")
        self.assertEqual(proposals.item(0, 3).text(), "karar yok")
        self.assertIn("uyarılar: thin", proposals.item(0, 6).text())
        self.assertNotIn(SECRET, proposals.item(0, 6).text())
        self.assertEqual(proposals.item(1, 4).text(), "%50")

        version = self.view.versions_tree.topLevelItem(0)
        self.assertIn("politika değişti", version.text(1))
        self.assertEqual(version.childCount(), 3)  # two nodes + "more not shown"
        self.assertEqual(version.child(1).text(3), "a")
        self.assertEqual(version.child(0).text(3), "kök")

        self.assertEqual(self.view.comparisons_table.item(0, 3).text(), "+1 / -2 / ~3")
        self.assertEqual(self.view.comparisons_table.item(0, 6).text(), "7")
        self.assertNotIn(SECRET, self.view.replans_table.item(0, 3).text())

    def test_node_with_task_jumps_to_that_task(self):
        self.view.set_project("demo")
        drain_workers()
        self._select(0)
        received = []
        self.view.task_selected.connect(received.append)
        version = self.view.versions_tree.topLevelItem(0)
        self.view._on_version_item_activated(version.child(1), 0)  # no task yet
        self.view._on_version_item_activated(version.child(0), 0)
        self.assertEqual(received, ["task_a"])

    def test_results_for_a_goal_or_project_no_longer_selected_are_dropped(self):
        self.view.set_project("demo")
        drain_workers()
        self._select(0)
        stale = self.view._summary_generation
        self._select(1)
        self.view._on_summary_loaded("demo", "goal_1", stale, summary("goal_1", title="Stale"))
        self.assertNotEqual(self.view.lbl_goal_header.text(), "Stale")
        self.view._on_summary_error("demo", "goal_1", stale, "boom")
        self.assertNotIn("boom", self.view.lbl_goal_meta.text())

        list_generation = self.view._list_generation
        self.view.set_project("other")
        self.view._on_goals_loaded("demo", list_generation, {"goals": [{"goal_id": "goal_x", "title": "X"}]})
        self.view._on_goals_error("demo", list_generation, "boom")
        drain_workers()
        titles = [self.view.goal_list.topLevelItem(i).text(0) for i in range(self.view.goal_list.topLevelItemCount())]
        self.assertNotIn("X", titles)
        self.assertNotIn("boom", self.view.lbl_status.text())

    def test_refresh_keeps_the_selected_goal_and_reloads_its_summary(self):
        self.view.set_project("demo")
        drain_workers()
        self._select(1)
        self.client.get_goal_summary.reset_mock()
        self.view.refresh()
        drain_workers()
        self.assertEqual(self.view.goal_list.currentItem().data(0, Qt.UserRole), "goal_2")
        self.client.get_goal_summary.assert_called_once_with("demo", "goal_2")

        # A goal that disappeared clears the detail.
        self.client.list_goals.return_value = {"goals": [{"goal_id": "goal_1", "title": "A"}], "truncated": True}
        self.view.refresh()
        drain_workers()
        self.assertIsNone(self.view.selected_goal_id)
        self.assertEqual(self.view.lbl_goal_header.text(), "Bir hedef seçin.")
        self.assertIn("En yeni 1 hedef", self.view.lbl_status.text())

        self.client.list_goals.return_value = {"goals": []}
        self.view.refresh()
        drain_workers()
        self.assertEqual(self.view.lbl_status.text(), "Bu projede görünür hedef yok.")

    def test_errors_are_shown_redacted(self):
        self.client.list_goals.side_effect = ApiError(403, f"denied {SECRET}")
        self.view.set_project("demo")
        drain_workers()
        self.assertIn("Hedefler alınamadı", self.view.lbl_status.text())
        self.assertNotIn(SECRET, self.view.lbl_status.text())

        self.client.list_goals.side_effect = None
        self.client.get_goal_summary.side_effect = ApiError(404, f"missing {SECRET}")
        self.view.refresh()
        drain_workers()
        self._select(0)
        self.assertIn("Plan özeti alınamadı", self.view.lbl_goal_meta.text())
        self.assertNotIn(SECRET, self.view.lbl_goal_meta.text())

        self.client.get_goal_summary.side_effect = None
        self.client.get_goal_summary.return_value = ["not", "a", "dict"]
        self._select(1)
        self.assertIn("Beklenmeyen yanıt", self.view.lbl_goal_meta.text())

    def test_deselecting_clears_the_detail(self):
        self.view.set_project("demo")
        drain_workers()
        self._select(0)
        self.view.goal_list.clearSelection()
        self.assertIsNone(self.view.selected_goal_id)
        self.assertEqual(self.view.proposals_table.rowCount(), 0)


class MainWindowGoalsTabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def test_window_has_goals_tab_that_follows_the_selected_project(self):
        client = MagicMock(spec=DesktopApiClient)
        client.is_uds = False
        client.base_url = "http://127.0.0.1:8000"
        client.socket_path = None
        client.list_goals.return_value = {"goals": []}
        window = VirtuosoMainWindow(api_client=client, refresh_interval_ms=0, auto_fetch=False)
        try:
            tabs = [window.center_tabs.tabText(i) for i in range(window.center_tabs.count())]
            self.assertIn("🎯 Hedefler && Planlar", tabs)
            window.selected_project = "demo"
            window._handle_fetch_success(
                ({"status": "ok"}, ["demo"], [], {}, None, None, {}, window._refresh_generation, "demo"),
                silent=True,
            )
            drain_workers()
            client.list_goals.assert_called_once_with("demo")
            self.assertEqual(window.goals_view.project, "demo")
        finally:
            dispose_widget(window)

if __name__ == "__main__":
    unittest.main()
