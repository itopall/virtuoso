"""Readability & simplification regressions for the Desktop V2 Projects view.

Covers: task detail drawer structure (summary first, collapsible technical
details, scrollable error summary), two-line task list rows with tooltips,
overflow menu for secondary actions, and no horizontal overflow in the drawer.
"""

import os
import unittest
from unittest.mock import MagicMock

if not os.environ.get("QT_QPA_PLATFORM"):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

import env_guards  # noqa: E402
from qt_cleanup import dispose_widget  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtWidgets import QApplication, QLabel, QStyleOptionViewItem

from virtuoso.ui.desktop.api_client import DesktopApiClient
from virtuoso.ui.desktop.detail_widgets import (
    TASK_AGENT_ROLE,
    TASK_STATUS_ROLE,
    TASK_TITLE_ROLE,
    WrapAnywhereLabel,
)
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow

LONG_ERROR = "OpenAI Codex v0.163.0\n--------\n" + "\n".join(
    f"workdir: /home/user/projects/.virtuoso/worktrees/e2e/task_{i:032d}/attempt-1" for i in range(30)
)


def _detail(status="failed", error=LONG_ERROR):
    return {
        "state": {
            "id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
            "project": "e2e-desktop-test",
            "status": status,
            "agent": "claude-code",
            "attempt": 3,
            "active_run_id": "run_383f4b67545a",
            "created_at": "2026-11-04T19:32:25.179634+00:00",
            "started_at": "2026-11-04T19:33:52.136189+00:00",
            "completed_at": "2026-11-05T07:16:31.384490+00:00",
            "requirement_resolution_id": "requirement_98de37adbc7e473a833fb06e7a0a57cc",
            "last_error_message": error,
        },
        "active_pid": 164731,
        "last_heartbeat": "2026-11-05T07:16:31Z",
        "workspace": {
            "workspace_id": "workspace_e146d931978f",
            "branch": "virtuoso/task/ad83acb453da/attempt-3",
            "worktree_path": ".virtuoso/worktrees/e2e-desktop-test/task_ad83acb453da",
        },
    }


class TestDesktopV2Readability(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        client = MagicMock(spec=DesktopApiClient)
        client.is_uds = False
        client.base_url = "http://127.0.0.1:8000"
        client.socket_path = None
        self.win = VirtuosoMainWindow(api_client=client, refresh_interval_ms=0, auto_fetch=False)

    def tearDown(self):
        dispose_widget(self.win)
        self.app.processEvents()

    def _load(self, detail):
        logs = {"content": "log line", "returned_lines": 1}
        self.win._handle_task_detail_loaded((detail, logs, "e2e-desktop-test", detail["state"]["id"], self.win._task_request_id))

    def test_technical_details_collapsed_by_default_and_hold_low_level_fields(self):
        self._load(_detail())
        self.assertFalse(self.win.tech_section.is_expanded())
        self.assertFalse(self.win.tech_section.content.isVisibleTo(self.win.right_widget))
        for lbl in (self.win.lbl_task_id, self.win.lbl_pid, self.win.lbl_fingerprint, self.win.lbl_worktree, self.win.lbl_run_id):
            self.assertTrue(self.win.tech_section.content.isAncestorOf(lbl))
        self.assertEqual(self.win.lbl_pid.text(), "164731")
        self.assertEqual(self.win.lbl_branch.text(), "virtuoso/task/ad83acb453da/attempt-3")
        self.assertIn("2026-11-04 19:33:52", self.win.lbl_timestamps.text())
        self.win.tech_section.toggle_button.click()
        self.assertTrue(self.win.tech_section.content.isVisibleTo(self.win.right_widget))

    def test_summary_shows_name_status_agent_and_actions_outside_details(self):
        self._load(_detail(status="review_pending", error=None))
        for w in (self.win.lbl_status, self.win.lbl_agent, self.win.lbl_attempt, self.win.btn_accept, self.win.btn_publish):
            self.assertFalse(self.win.tech_section.isAncestorOf(w))
        self.assertEqual(self.win.lbl_status.text(), "REVIEW_PENDING")
        self.assertEqual(self.win.lbl_agent.text(), "claude-code")
        self.assertTrue(self.win.btn_accept.isEnabled())
        self.assertTrue(self.win.lbl_review_status.isVisibleTo(self.win.right_widget))
        self.assertFalse(self.win.error_section.isVisibleTo(self.win.right_widget))

    def test_error_summary_is_separate_scrollable_and_complete(self):
        self._load(_detail())
        self.assertTrue(self.win.error_section.isVisibleTo(self.win.right_widget))
        self.assertEqual(self.win.lbl_error.text(), LONG_ERROR)
        self.assertTrue(self.win.lbl_error.isReadOnly())
        self.assertLessEqual(self.win.lbl_error.maximumHeight(), 150)

    def test_secondary_actions_live_in_overflow_menu(self):
        menu_actions = self.win.task_more_menu.actions()
        for act in (self.win.btn_nav_session, self.win.btn_nav_worktree, self.win.btn_nav_pr,
                    self.win.btn_nav_execution, self.win.btn_approve_plan, self.win.btn_replan):
            self.assertIn(act, menu_actions)

    def test_wrap_label_keeps_raw_text(self):
        raw = ".virtuoso/worktrees/e2e-desktop-test/task_ad83acb453da45b1bd7ebf1b27c2bff9"
        lbl = WrapAnywhereLabel(raw)
        self.assertEqual(lbl.text(), raw)
        self.assertEqual(lbl.toolTip(), raw)
        self.assertNotEqual(QLabel.text(lbl), raw)  # display text carries break hints

    def test_task_list_two_line_rows_with_tooltips(self):
        self.win._handle_fetch_success(
            (
                {"status": "ok"},
                ["e2e-desktop-test"],
                [{"id": "task_1", "state": {"id": "task_1", "project": "e2e-desktop-test", "status": "succeeded", "agent": "codex"}}],
                {"nodes": [{"id": "task_1", "title": "Factorial Math Utils Implementation"}], "edges": []},
            ),
            silent=True,
        )
        self.assertTrue(self.win.tree_widget.isHeaderHidden())
        self.assertTrue(self.win.tree_widget.isColumnHidden(1))
        item = self.win.tree_widget.topLevelItem(0).child(0)
        self.assertEqual(item.data(0, TASK_TITLE_ROLE), "Factorial Math Utils Implementation")
        self.assertEqual(item.data(0, TASK_STATUS_ROLE), "SUCCEEDED")
        self.assertEqual(item.data(0, TASK_AGENT_ROLE), "codex")
        self.assertIn("task_1", item.toolTip(0))
        self.assertIn("SUCCEEDED", item.toolTip(0))
        delegate = self.win.tree_widget.itemDelegate()
        option = QStyleOptionViewItem()
        option.font = self.win.tree_widget.font()
        idx = self.win.tree_widget.indexFromItem(item)
        fm_h = self.win.tree_widget.fontMetrics().height()
        self.assertGreaterEqual(delegate.sizeHint(option, idx).height(), 2 * fm_h)

    def test_drawer_content_never_wider_than_overlay_at_1366(self):
        self._load(_detail())
        self.win.resize(1366, 768)
        self.win.show()
        self.app.processEvents()
        self.win._toggle_details_drawer(True)
        self.win.tech_section.set_expanded(True)
        self.app.processEvents()
        viewport_w = self.win.right_scroll.viewport().width()
        self.assertLessEqual(self.win.right_widget.width(), viewport_w)
        self.assertLessEqual(self.win.right_widget.minimumSizeHint().width(), viewport_w)


if __name__ == "__main__":
    unittest.main()
