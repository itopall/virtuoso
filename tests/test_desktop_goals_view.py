"""Desktop goals & plans view (#88 P1-3): read-only goal list and plan summary."""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import env_guards  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox  # noqa: E402

from qt_cleanup import dispose_widget, drain_workers  # noqa: E402
from virtuoso.ui.desktop.api_client import ApiError, DesktopApiClient  # noqa: E402
from virtuoso.ui.desktop.dialogs import (  # noqa: E402
    CreateGoalDialog,
    GeneratePlanDialog,
    CreatePlanIntegrationDialog,
    PlanExecutionConfirmDialog,
)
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
        "can_generate": True,
        "can_execute": True,
        "planners": ["fake", "other"],
        "proposals": [
            {"plan_id": "plan_old", "planner": "fake", "status": "generated", "decision": "approved",
             "summary": "Old plan", "confidence": 0.5, "node_count": 2, "edge_count": 1,
             "warnings": [], "failure_reason": None},
            {"plan_id": "plan_new", "planner": "fake", "status": "failed", "decision": None,
             "summary": "New plan", "confidence": 0.9, "node_count": 0, "edge_count": 0,
             "warnings": ["thin"], "failure_reason": SECRET},
        ],
        "versions": [
            {"version_id": "ver_2", "version": 2, "summary": "Second", "execution_status": "approved",
             "policy_stale": False, "failure_reason": None, "node_count": 0, "nodes": [],
             "active_node_count": 0, "can_activate": True, "can_cancel": True},
            {"version_id": "ver_1", "version": 1, "summary": "First", "execution_status": "active",
             "policy_stale": True, "failure_reason": None, "node_count": 3,
             "active_node_count": 1, "can_activate": False, "can_cancel": False,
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
             "reason": f"scope {SECRET}", "created_at": "2026-12-01T00:00:00Z",
             "source_is_current": True, "generated_plan_ids": []},
            {"request_id": "req_0", "source_plan_version": "ver_0", "requested_by": "operator:local",
             "reason": "old", "created_at": "2026-11-01T00:00:00Z",
             "source_is_current": False, "generated_plan_ids": ["plan_old"]},
        ],
    }
    value["plan_publish"] = {
        "available": True, "policy_allows": True, "can_propose": True,
        "integrations": [
            {"integration_id": "int_old", "plan_version_id": "ver_0", "status": "superseded", "target_branch": "main",
             "integration_commit": None, "node_count": 1, "failure_reason": None,
             "can_validate": False, "can_propose_publish": False},
            {"integration_id": "int_1", "plan_version_id": "ver_2", "status": "ready", "target_branch": "main",
             "integration_commit": "abc123def456", "node_count": 2, "failure_reason": f"x {SECRET}",
             "can_validate": True, "can_propose_publish": True},
        ],
        "publishes": [
            {"publish_id": "pub_done", "integration_id": "int_old", "status": "published", "target_branch": "main",
             "source_commit": "aaa", "merge_commit": "bbb", "authorized_by": "operator:local",
             "failure_reason": None, "can_preflight": False, "can_publish": False},
            {"publish_id": "pub_1", "integration_id": "int_1", "status": "ready", "target_branch": "main",
             "source_commit": "abc123def456", "merge_commit": None, "authorized_by": None,
             "failure_reason": None, "can_preflight": True, "can_publish": True},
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
            "can_create": True,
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
        self.assertNotIn(SECRET, self.view.replans_table.item(1, 3).text())
        self.assertEqual(self.view.replans_table.item(0, 5).text(), "plan_old")
        self.assertIn("güncel değil", self.view.replans_table.item(0, 1).text())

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


def accepted_dialog(**values):
    dialog = MagicMock()
    dialog.exec.return_value = QDialog.Accepted
    for name, value in values.items():
        getattr(dialog, name).return_value = value
    return MagicMock(return_value=dialog)


class GoalsViewActionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.client = MagicMock(spec=DesktopApiClient)
        self.client.list_goals.return_value = {
            "goals": [{"goal_id": "goal_1", "title": "Ship feature", "status": "open"}],
            "can_create": True,
        }
        self.client.get_goal_summary.side_effect = lambda project, goal_id: summary(goal_id)
        self.view = GoalsView(self.client)

    def tearDown(self):
        dispose_widget(self.view)

    def _open_goal(self):
        self.view.set_project("demo")
        drain_workers()
        self.view.goal_list.setCurrentItem(self.view.goal_list.topLevelItem(0))
        drain_workers()

    def test_actions_follow_permission_flags(self):
        self.assertFalse(self.view.btn_new_goal.isEnabled())
        self.client.list_goals.return_value = {"goals": [{"goal_id": "goal_1", "title": "A"}], "can_create": False}
        self.client.get_goal_summary.side_effect = lambda p, g: summary(g, can_generate=False)
        self._open_goal()
        self.assertFalse(self.view.btn_new_goal.isEnabled())
        self.assertFalse(self.view.btn_generate_plan.isEnabled())
        self.assertIn("yetkiniz yok", self.view.btn_generate_plan.toolTip())
        with patch("virtuoso.ui.desktop.goals_view.CreateGoalDialog") as dialog:
            self.view._create_goal()
            self.view._generate_plan()
        dialog.assert_not_called()

        self.client.get_goal_summary.side_effect = lambda p, g: summary(g, planners=[])
        self.view._load_summary("demo", "goal_1")
        drain_workers()
        self.assertFalse(self.view.btn_generate_plan.isEnabled())

    def test_create_goal_selects_the_new_goal(self):
        self._open_goal()
        self.assertTrue(self.view.btn_new_goal.isEnabled())
        self.client.create_goal.return_value = {"goal_id": "goal_new"}
        self.client.list_goals.return_value = {
            "goals": [{"goal_id": "goal_new", "title": "New"}, {"goal_id": "goal_1", "title": "A"}],
            "can_create": True,
        }
        with patch("virtuoso.ui.desktop.goals_view.CreateGoalDialog", accepted_dialog(get_values=("New", "Desc"))):
            self.view._create_goal()
            self.assertFalse(self.view.btn_new_goal.isEnabled())  # busy until the daemon answers
            drain_workers()
        self.client.create_goal.assert_called_once_with("demo", "New", "Desc")
        self.assertEqual(self.view.selected_goal_id, "goal_new")
        self.client.get_goal_summary.assert_called_with("demo", "goal_new")
        self.assertTrue(self.view.btn_new_goal.isEnabled())

    def test_cancelled_dialog_sends_nothing(self):
        self._open_goal()
        rejected = MagicMock()
        rejected.return_value.exec.return_value = QDialog.Rejected
        with patch("virtuoso.ui.desktop.goals_view.CreateGoalDialog", rejected), \
                patch("virtuoso.ui.desktop.goals_view.GeneratePlanDialog", rejected):
            self.view._create_goal()
            self.view._generate_plan()
        self.client.create_goal.assert_not_called()
        self.client.generate_plan.assert_not_called()

    def test_generate_plan_reloads_the_summary_and_reports_failure(self):
        self._open_goal()
        self.assertTrue(self.view.btn_generate_plan.isEnabled())
        self.client.generate_plan.return_value = {"status": "failed", "failure_reason": f"bad {SECRET}"}
        self.client.get_goal_summary.reset_mock()
        with patch("virtuoso.ui.desktop.goals_view.GeneratePlanDialog", accepted_dialog(get_planner="other")) as dialog:
            self.view._generate_plan()
            drain_workers()
        self.assertEqual(dialog.call_args.args[1], ["fake", "other"])
        self.client.generate_plan.assert_called_once_with("demo", "goal_1", "other")
        self.client.get_goal_summary.assert_called_once_with("demo", "goal_1")
        self.assertIn("geçerli bir plan üretemedi", self.view.lbl_status.text())
        self.assertNotIn(SECRET, self.view.lbl_status.text())

        self.client.generate_plan.return_value = {"status": "generated"}
        with patch("virtuoso.ui.desktop.goals_view.GeneratePlanDialog", accepted_dialog(get_planner="fake")):
            self.view._generate_plan()
            drain_workers()
        self.assertIn("Plan teklifi üretildi", self.view.lbl_status.text())

    def test_generate_replan_needs_a_current_request(self):
        self._open_goal()
        self.assertFalse(self.view.btn_generate_replan.isEnabled())
        self.view.replans_table.selectRow(0)  # req_0: source is an old version
        self.assertFalse(self.view.btn_generate_replan.isEnabled())
        with patch("virtuoso.ui.desktop.goals_view.GeneratePlanDialog") as dialog:
            self.view._generate_replan()
        dialog.assert_not_called()
        self.view.replans_table.selectRow(1)  # req_1: source is current
        self.assertTrue(self.view.btn_generate_replan.isEnabled())
        self.client.generate_replan.return_value = {"status": "generated"}
        with patch("virtuoso.ui.desktop.goals_view.GeneratePlanDialog", accepted_dialog(get_planner="fake")) as dialog:
            self.view._generate_replan()
            drain_workers()
        self.assertTrue(dialog.call_args.kwargs["replan"])
        self.assertNotIn(SECRET, dialog.call_args.args[0])
        self.client.generate_replan.assert_called_once_with("demo", "goal_1", "req_1", "fake")

    def test_errors_are_shown_redacted_and_results_for_other_projects_ignored(self):
        self._open_goal()
        self.client.create_goal.side_effect = ApiError(400, f"Goal title is invalid {SECRET}")
        with patch("virtuoso.ui.desktop.goals_view.CreateGoalDialog", accepted_dialog(get_values=("x", "y"))), \
                patch("virtuoso.ui.desktop.goals_view.QMessageBox.critical") as critical:
            self.view._create_goal()
            drain_workers()
        message = critical.call_args.args[2]
        self.assertIn("Goal title is invalid", message)
        self.assertNotIn(SECRET, message)
        self.assertTrue(self.view.btn_new_goal.isEnabled())

        # The project changed while the planner ran: nothing is reloaded for it.
        # (Only the attribute changes here: the call runs on a worker thread.)
        def switch_project(*_args):
            self.view.project = "other"
            return {"status": "generated"}

        self.client.generate_plan.side_effect = switch_project
        self.client.get_goal_summary.reset_mock()
        with patch("virtuoso.ui.desktop.goals_view.GeneratePlanDialog", accepted_dialog(get_planner="fake")):
            self.view._generate_plan()
            drain_workers()
        self.client.get_goal_summary.assert_not_called()

        self.view.project = "demo"
        self.client.create_goal.side_effect = lambda *args: switch_project() and {"goal_id": "goal_z"}
        with patch("virtuoso.ui.desktop.goals_view.CreateGoalDialog", accepted_dialog(get_values=("x", "y"))):
            self.view._create_goal()
            drain_workers()
        self.assertNotEqual(self.view.selected_goal_id, "goal_z")


class GoalsViewExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.client = MagicMock(spec=DesktopApiClient)
        self.client.list_goals.return_value = {"goals": [{"goal_id": "goal_1", "title": "Ship"}], "can_create": True}
        self.client.get_goal_summary.side_effect = lambda project, goal_id: summary(goal_id)
        self.view = GoalsView(self.client)
        self.view.set_project("demo")
        drain_workers()
        self.view.goal_list.setCurrentItem(self.view.goal_list.topLevelItem(0))
        drain_workers()

    def tearDown(self):
        dispose_widget(self.view)

    def _version_item(self, version_id):
        tree = self.view.versions_tree
        for index in range(tree.topLevelItemCount()):
            item = tree.topLevelItem(index)
            if item.toolTip(0) == version_id:
                return item
        raise AssertionError(version_id)

    def test_buttons_follow_the_selected_version(self):
        self.assertFalse(self.view.btn_activate.isEnabled())
        self.assertIn("sürüm seçin", self.view.btn_activate.toolTip())
        running = self._version_item("ver_1")
        self.view.versions_tree.setCurrentItem(running.child(0))  # a node selects its version
        self.assertFalse(self.view.btn_activate.isEnabled())
        self.assertFalse(self.view.btn_cancel_plan.isEnabled())
        self.assertIn("1 düğüm çalışıyor", self.view.btn_cancel_plan.toolTip())
        self.assertIn("onaylı", self.view.btn_activate.toolTip())
        with patch("virtuoso.ui.desktop.goals_view.PlanExecutionConfirmDialog") as dialog:
            self.view._activate_version()
            self.view._cancel_version()
        dialog.assert_not_called()
        self.view.versions_tree.setCurrentItem(self._version_item("ver_2"))
        self.assertTrue(self.view.btn_activate.isEnabled())
        self.assertTrue(self.view.btn_cancel_plan.isEnabled())

    def test_without_operator_rights_nothing_is_offered(self):
        self.client.get_goal_summary.side_effect = lambda p, g: summary(
            g, can_execute=False,
            versions=[dict(summary()["versions"][0], can_activate=False, can_cancel=False)],
        )
        self.view._load_summary("demo", "goal_1")
        drain_workers()
        self.view.versions_tree.setCurrentItem(self.view.versions_tree.topLevelItem(0))
        self.assertFalse(self.view.btn_activate.isEnabled())
        self.assertIn("operatöre", self.view.btn_activate.toolTip())
        self.assertIn("operatöre", self.view.btn_cancel_plan.toolTip())

    def test_activate_confirms_then_reloads_and_keeps_the_notice(self):
        self.view.versions_tree.setCurrentItem(self._version_item("ver_2"))
        self.client.activate_plan.return_value = {"status": "active"}
        self.client.list_goals.reset_mock()
        with patch("virtuoso.ui.desktop.goals_view.PlanExecutionConfirmDialog", accepted_dialog()) as dialog:
            self.view._activate_version()
            drain_workers()
        self.assertEqual(dialog.call_args.args[0], "activate")
        self.assertIn("v2 (ver_2)", dialog.call_args.args[1])
        self.client.activate_plan.assert_called_once_with("demo", "goal_1", "ver_2")
        self.client.list_goals.assert_called_once_with("demo")
        self.assertIn("Sürüm aktive edildi", self.view.lbl_status.text())
        self.assertIn("Aktif", self.view.lbl_status.text())
        self.assertEqual(self.view.selected_goal_id, "goal_1")

    def test_cancel_refusal_is_shown_redacted_and_declining_sends_nothing(self):
        self.view.versions_tree.setCurrentItem(self._version_item("ver_2"))
        declined = MagicMock()
        declined.return_value.exec.return_value = QDialog.Rejected
        with patch("virtuoso.ui.desktop.goals_view.PlanExecutionConfirmDialog", declined):
            self.view._cancel_version()
        self.client.cancel_plan.assert_not_called()

        self.client.cancel_plan.side_effect = ApiError(409, f"plan_has_active_nodes {SECRET}")
        with patch("virtuoso.ui.desktop.goals_view.PlanExecutionConfirmDialog", accepted_dialog()) as dialog, \
                patch("virtuoso.ui.desktop.goals_view.QMessageBox.critical") as critical:
            self.view._cancel_version()
            drain_workers()
        self.assertEqual(dialog.call_args.args[0], "cancel")
        self.assertIn("plan_has_active_nodes", critical.call_args.args[2])
        self.assertNotIn(SECRET, critical.call_args.args[2])

        # Result for a project no longer selected: nothing reloads.
        self.client.cancel_plan.side_effect = None
        self.view.versions_tree.setCurrentItem(self._version_item("ver_2"))

        def switch_project(*_args):
            self.view.project = "other"
            return {"status": "cancelled"}

        self.client.cancel_plan.side_effect = switch_project
        self.client.list_goals.reset_mock()
        with patch("virtuoso.ui.desktop.goals_view.PlanExecutionConfirmDialog", accepted_dialog()):
            self.view._cancel_version()
            drain_workers()
        self.client.list_goals.assert_not_called()


class GoalsViewPublishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.client = MagicMock(spec=DesktopApiClient)
        self.client.list_goals.return_value = {"goals": [{"goal_id": "goal_1", "title": "Ship"}], "can_create": True}
        self.client.get_goal_summary.side_effect = lambda project, goal_id: summary(goal_id)
        self.view = GoalsView(self.client)
        self.view.set_project("demo")
        drain_workers()
        self.view.goal_list.setCurrentItem(self.view.goal_list.topLevelItem(0))
        drain_workers()

    def tearDown(self):
        dispose_widget(self.view)

    def _select(self, table, value):
        for row in range(table.rowCount()):
            if table.item(row, 0).text() == value:
                table.selectRow(row)
                return
        raise AssertionError(value)

    def test_tables_show_records_redacted_and_buttons_need_a_selection(self):
        self.assertIn("Adımlar", self.view.lbl_publish_state.text())
        self.assertEqual(self.view.integrations_table.item(0, 0).text(), "int_1")  # newest first
        self.assertNotIn(SECRET, self.view.integrations_table.item(0, 6).text())
        self.assertEqual(self.view.publishes_table.item(1, 4).text(), "aaa → bbb")
        for button in (self.view.btn_validate_integration, self.view.btn_propose_publish,
                       self.view.btn_preflight, self.view.btn_publish, self.view.btn_create_integration):
            self.assertFalse(button.isEnabled())
        self._select(self.view.integrations_table, "int_old")
        self.assertFalse(self.view.btn_validate_integration.isEnabled())
        self.assertIn("güncel bir entegrasyon", self.view.btn_validate_integration.toolTip())
        self._select(self.view.integrations_table, "int_1")
        self.assertTrue(self.view.btn_validate_integration.isEnabled())
        self.assertTrue(self.view.btn_propose_publish.isEnabled())
        self._select(self.view.publishes_table, "pub_done")
        self.assertFalse(self.view.btn_publish.isEnabled())
        with patch("virtuoso.ui.desktop.goals_view.PlanExecutionConfirmDialog") as dialog:
            self.view._publish()
            self.view._preflight_publish()
        dialog.assert_not_called()
        self.client.preflight_plan_publish.assert_not_called()

    def test_publish_state_explains_missing_service_or_policy(self):
        for publish, text in (({"available": False}, "yapılandırılmamış"),
                              ({"available": True, "policy_allows": False}, "politikası")):
            self.client.get_goal_summary.side_effect = lambda p, g, publish=publish: summary(g, plan_publish=publish)
            self.view._load_summary("demo", "goal_1")
            drain_workers()
            self.assertIn(text, self.view.lbl_publish_state.text())

    def test_integration_steps_call_the_daemon_and_reload(self):
        self.client.get_goal_summary.side_effect = lambda p, g: summary(
            g, versions=[dict(summary()["versions"][0], execution_status="completed", can_integrate=True)]
        )
        self.view._load_summary("demo", "goal_1")
        drain_workers()
        self.assertTrue(self.view.btn_create_integration.isEnabled())
        self.client.create_plan_integration.return_value = {"status": "composed"}
        with patch("virtuoso.ui.desktop.goals_view.CreatePlanIntegrationDialog",
                   accepted_dialog(get_target_branch="release")) as dialog:
            self.view._create_integration()
            drain_workers()
        self.assertIn("v2 (ver_2)", dialog.call_args.args[0])
        self.client.create_plan_integration.assert_called_once_with("demo", "goal_1", "ver_2", "release")
        self.assertIn("Entegrasyon oluşturuldu. Durum: composed", self.view.lbl_status.text())

        self.client.validate_plan_integration.return_value = {"status": "validation_failed", "failure_reason": SECRET}
        self._select(self.view.integrations_table, "int_1")
        self.view._validate_integration()
        drain_workers()
        self.client.validate_plan_integration.assert_called_once_with("demo", "goal_1", "int_1")
        self.assertIn("validation_failed", self.view.lbl_status.text())
        self.assertNotIn(SECRET, self.view.lbl_status.text())

        self.client.create_plan_publish.return_value = {"status": "proposed"}
        self._select(self.view.integrations_table, "int_1")
        self.view._propose_publish()
        drain_workers()
        self.client.create_plan_publish.assert_called_once_with("demo", "goal_1", "int_1")

        self.client.preflight_plan_publish.return_value = {"status": "ready"}
        self._select(self.view.publishes_table, "pub_1")
        self.view._preflight_publish()
        drain_workers()
        self.client.preflight_plan_publish.assert_called_once_with("demo", "goal_1", "pub_1")

        rejected = MagicMock()
        rejected.return_value.exec.return_value = QDialog.Rejected
        with patch("virtuoso.ui.desktop.goals_view.CreatePlanIntegrationDialog", rejected):
            self.view._create_integration()
        self.client.create_plan_integration.assert_called_once()

    def test_publish_needs_the_irreversible_confirmation(self):
        self._select(self.view.publishes_table, "pub_1")
        self.assertTrue(self.view.btn_publish.isEnabled())
        declined = MagicMock()
        declined.return_value.exec.return_value = QDialog.Rejected
        with patch("virtuoso.ui.desktop.goals_view.PlanExecutionConfirmDialog", declined):
            self.view._publish()
        self.client.publish_plan.assert_not_called()

        self.client.publish_plan.side_effect = ApiError(409, f"plan_publish_not_ready {SECRET}")
        with patch("virtuoso.ui.desktop.goals_view.PlanExecutionConfirmDialog", accepted_dialog()) as dialog, \
                patch("virtuoso.ui.desktop.goals_view.QMessageBox.critical") as critical:
            self.view._publish()
            drain_workers()
        self.assertEqual(dialog.call_args.args[0], "publish")
        self.assertIn("Hedef dal: main", dialog.call_args.args[1])
        self.assertIn("plan_publish_not_ready", critical.call_args.args[2])
        self.assertNotIn(SECRET, critical.call_args.args[2])

        def switch_project(*_args):
            self.view.project = "other"
            return {"status": "published"}

        self.client.publish_plan.side_effect = switch_project
        self.client.list_goals.reset_mock()
        self._select(self.view.publishes_table, "pub_1")
        with patch("virtuoso.ui.desktop.goals_view.PlanExecutionConfirmDialog", accepted_dialog()):
            self.view._publish()
            drain_workers()
        self.client.list_goals.assert_not_called()


class GoalDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def test_create_goal_dialog_requires_title_and_description(self):
        dialog = CreateGoalDialog("demo")
        try:
            self.assertEqual(dialog.title_edit.maxLength(), 300)
            with patch("virtuoso.ui.desktop.dialogs.QMessageBox.warning") as warning:
                dialog._validate_and_accept()
                self.assertEqual(dialog.result(), 0)
                dialog.title_edit.setText("  Ship  ")
                dialog.description_edit.setPlainText("x" * 32001)
                dialog._validate_and_accept()
                self.assertEqual(warning.call_count, 2)
            dialog.description_edit.setPlainText("  Do it  ")
            dialog._validate_and_accept()
            self.assertEqual(dialog.result(), QDialog.Accepted)
            self.assertEqual(dialog.get_values(), ("Ship", "Do it"))
        finally:
            dispose_widget(dialog)

    def test_execution_dialog_needs_explicit_acknowledgement(self):
        for action, title in (("activate", "Plan Sürümünü Aktive Et"), ("cancel", "Planı İptal Et")):
            dialog = PlanExecutionConfirmDialog(action, "Hedef: <b>x</b>")
            try:
                self.assertEqual(dialog.windowTitle(), title)
                self.assertFalse(dialog.ok_button.isEnabled())
                dialog._accept_if_confirmed()
                self.assertEqual(dialog.result(), 0)
                dialog.confirm_check.setChecked(True)
                self.assertTrue(dialog.ok_button.isEnabled())
                dialog._accept_if_confirmed()
                self.assertEqual(dialog.result(), QDialog.Accepted)
            finally:
                dispose_widget(dialog)

    def test_publish_confirmation_and_integration_dialog(self):
        dialog = PlanExecutionConfirmDialog("publish", "Publish: pub_1")
        try:
            self.assertEqual(dialog.windowTitle(), "Planı Publish Et")
            self.assertFalse(dialog.ok_button.isEnabled())
        finally:
            dispose_widget(dialog)
        integration = CreatePlanIntegrationDialog("Sürüm: v1")
        try:
            self.assertEqual(integration.get_target_branch(), "")
            integration.branch_edit.setText("  release  ")
            self.assertEqual(integration.get_target_branch(), "release")
        finally:
            dispose_widget(integration)

    def test_generate_plan_dialog_lists_planners_as_plain_text(self):
        dialog = GeneratePlanDialog("Hedef: <b>x</b>", ["fake", "other"], replan=True)
        try:
            self.assertEqual(dialog.planner_combo.count(), 2)
            dialog.planner_combo.setCurrentIndex(1)
            self.assertEqual(dialog.get_planner(), "other")
            self.assertEqual(dialog.windowTitle(), "Revizyon Planı Üret")
        finally:
            dispose_widget(dialog)
        empty = GeneratePlanDialog("Hedef", [])
        try:
            ok = empty.findChild(QDialogButtonBox).button(QDialogButtonBox.Ok)
            self.assertFalse(ok.isEnabled())
            self.assertEqual(empty.get_planner(), "")
        finally:
            dispose_widget(empty)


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
