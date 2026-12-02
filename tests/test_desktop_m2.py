"""Unit and regression tests for Virtuoso Desktop M2 (Agent Sessions, Worktrees, PR Reviews)."""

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

from PySide6.QtWidgets import QApplication, QDialog, QPushButton

from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.configuration import Settings
from virtuoso.core.authorization import (
    AuthorizationDenied,
    AuthorizationService,
    Principal,
    PrincipalSource,
    PrincipalType,
)
from virtuoso.core.models import (
    WorkspaceState,
    WorkspaceStatus,
    ReviewRecord,
    ReviewStatus,
)
from virtuoso.core.task_service import CoordinationService
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.storage.authorization_policy import bootstrap_authorization_policy
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.review_store import ReviewStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.ui.desktop.api_client import ApiError, DesktopApiClient
from virtuoso.ui.desktop.dialogs import TargetSyncDialog
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow
from virtuoso.ui.desktop.pr_review_view import PRReviewPanel, ci_refresh_state
from virtuoso.ui.desktop.sessions_view import SessionsPanel
from virtuoso.ui.desktop.worktree_view import WorktreePanel


class TestDesktopSessionsPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.sample_sessions = [
            {
                "session_id": "run_001",
                "run_id": "run_001",
                "task_id": "task_1",
                "project": "proj_a",
                "agent": "codex",
                "attempt": 1,
                "status": "running",
                "is_active": True,
                "started_at": "2026-11-04T12:00:00Z",
                "completed_at": "",
                "exit_code": None,
                "error": "",
                "workspace_id": "ws_1",
                "workspace_path": "/var/run/virtuoso/wt1",
                "log_preview": "Compiling assets...",
            },
            {
                "session_id": "run_002",
                "run_id": "run_002",
                "task_id": "task_2",
                "project": "proj_a",
                "agent": "claude",
                "attempt": 2,
                "status": "succeeded",
                "is_active": False,
                "started_at": "2026-11-04T11:00:00Z",
                "completed_at": "2026-11-04T11:05:00Z",
                "exit_code": 0,
                "error": "",
                "workspace_id": "ws_2",
                "workspace_path": "/var/run/virtuoso/wt2",
                "log_preview": "All tests passed successfully.",
            },
            {
                "session_id": "run_003",
                "run_id": "run_003",
                "task_id": "task_1",
                "project": "proj_a",
                "agent": "antigravity",
                "attempt": 1,
                "status": "failed",
                "is_active": False,
                "started_at": "2026-11-04T10:00:00Z",
                "completed_at": "2026-11-04T10:02:00Z",
                "exit_code": 1,
                "error": "SyntaxError in script",
                "workspace_id": "ws_3",
                "workspace_path": "/var/run/virtuoso/wt3",
                "log_preview": "SyntaxError: unexpected token",
            },
        ]

    def test_sessions_panel_renders_and_counts(self):
        panel = SessionsPanel()
        panel.set_sessions(self.sample_sessions)

        self.assertEqual(panel.table.rowCount(), 3)
        self.assertIn("1 aktif", panel.lbl_title.text())
        self.assertIn("2 sonlanmış", panel.lbl_title.text())

        # Check Active session rendering
        item_status = panel.table.item(0, 0)
        self.assertEqual(item_status.text(), "● AKTİF")

        # Check Agent name
        item_agent = panel.table.item(0, 1)
        self.assertEqual(item_agent.text(), "codex")

    def test_sessions_panel_agent_filtering(self):
        panel = SessionsPanel()
        panel.set_sessions(self.sample_sessions)

        # Filter by "claude"
        idx = panel.agent_filter_combo.findText("claude")
        self.assertGreater(idx, 0)
        panel.agent_filter_combo.setCurrentIndex(idx)

        self.assertEqual(panel.table.rowCount(), 1)
        self.assertEqual(panel.table.item(0, 1).text(), "claude")

    def test_sessions_panel_status_filtering(self):
        panel = SessionsPanel()
        panel.set_sessions(self.sample_sessions)

        # Filter active only (index 1)
        panel.status_filter_combo.setCurrentIndex(1)
        self.assertEqual(panel.table.rowCount(), 1)
        self.assertEqual(panel.table.item(0, 0).text(), "● AKTİF")

        # Filter finished only (index 2)
        panel.status_filter_combo.setCurrentIndex(2)
        self.assertEqual(panel.table.rowCount(), 2)

    def test_sessions_panel_task_filter_and_clear(self):
        panel = SessionsPanel()
        panel.set_sessions(self.sample_sessions)

        panel.filter_by_task("task_2")
        self.assertEqual(panel.table.rowCount(), 1)
        self.assertFalse(panel.lbl_task_filter.isHidden())
        self.assertIn("task_2", panel.lbl_task_filter.text())

        panel.clear_task_filter()
        self.assertEqual(panel.table.rowCount(), 3)
        self.assertTrue(panel.lbl_task_filter.isHidden())

    def test_sessions_panel_jump_navigation(self):
        panel = SessionsPanel()
        panel.set_sessions(self.sample_sessions)

        selected_tasks = []
        panel.task_selected.connect(selected_tasks.append)

        # Select row 1 (task_2) and click jump button
        panel.table.selectRow(1)
        self.assertTrue(panel.btn_jump_to_task.isEnabled())
        panel.btn_jump_to_task.click()

        self.assertEqual(selected_tasks, ["task_2"])

    def test_sessions_panel_offline_status(self):
        panel = SessionsPanel()
        panel.set_sessions(self.sample_sessions)

        panel.set_connection_status(False, "Socket connection dropped")
        self.assertFalse(panel.disconnect_banner.isHidden())
        self.assertIn("Socket connection dropped", panel.disconnect_banner.text())
        # Buffer preserved
        self.assertEqual(panel.table.rowCount(), 3)

        panel.set_connection_status(True)
        self.assertTrue(panel.disconnect_banner.isHidden())

    def test_sessions_panel_server_side_pagination_and_navigation_over_100(self):
        panel = SessionsPanel()
        page_requests = []
        panel.page_requested.connect(lambda off, lim: page_requests.append((off, lim)))

        # Simulate 120 total records on backend, paged in batches of 50
        page1 = [
            {
                "session_id": f"run_{i:03d}",
                "run_id": f"run_{i:03d}",
                "task_id": f"task_{i}",
                "project": "proj_a",
                "agent": "codex",
                "attempt": 1,
                "status": "succeeded",
                "is_active": False,
            }
            for i in range(1, 51)
        ]
        page2 = [
            {
                "session_id": f"run_{i:03d}",
                "run_id": f"run_{i:03d}",
                "task_id": f"task_{i}",
                "project": "proj_a",
                "agent": "codex",
                "attempt": 1,
                "status": "succeeded",
                "is_active": False,
            }
            for i in range(51, 101)
        ]
        page3 = [
            {
                "session_id": f"run_{i:03d}",
                "run_id": f"run_{i:03d}",
                "task_id": f"task_{i}",
                "project": "proj_a",
                "agent": "codex",
                "attempt": 1,
                "status": "succeeded",
                "is_active": False,
            }
            for i in range(101, 121)
        ]

        # Load page 1 from backend payload
        panel.set_sessions({"sessions": page1, "total": 120, "offset": 0, "limit": 50})

        self.assertEqual(panel.table.rowCount(), 50)
        self.assertIn("Sayfa 1 / 3", panel.lbl_page_info.text())
        self.assertIn("Toplam: 120", panel.lbl_page_info.text())
        self.assertFalse(panel.btn_prev_page.isEnabled())
        self.assertTrue(panel.btn_next_page.isEnabled())

        # Click next page -> emits page_requested(50, 50)
        panel.btn_next_page.click()
        self.assertEqual(page_requests, [(50, 50)])

        # Feed backend response for page 2
        panel.set_sessions({"sessions": page2, "total": 120, "offset": 50, "limit": 50})
        self.assertEqual(panel.table.rowCount(), 50)
        self.assertIn("Sayfa 2 / 3", panel.lbl_page_info.text())
        self.assertTrue(panel.btn_prev_page.isEnabled())
        self.assertTrue(panel.btn_next_page.isEnabled())

        # Click next page again -> emits page_requested(100, 50)
        panel.btn_next_page.click()
        self.assertEqual(page_requests, [(50, 50), (100, 50)])

        # Feed backend response for page 3 (records 101 to 120, demonstrating access > 100)
        panel.set_sessions({"sessions": page3, "total": 120, "offset": 100, "limit": 50})
        self.assertEqual(panel.table.rowCount(), 20)
        self.assertIn("Sayfa 3 / 3", panel.lbl_page_info.text())
        self.assertIn("Gösterilen: 20", panel.lbl_page_info.text())
        self.assertTrue(panel.btn_prev_page.isEnabled())
        self.assertFalse(panel.btn_next_page.isEnabled())

        # Click previous page -> navigates back to offset 50
        panel.btn_prev_page.click()
        self.assertEqual(page_requests, [(50, 50), (100, 50), (50, 50)])


class TestDesktopWorktreePanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.sample_workspaces = [
            {
                "workspace_id": "ws_clean_1",
                "task_id": "task_1",
                "attempt": 1,
                "status": "ready",
                "git_status": "clean",
                "changed_files": [],
                "insertions": 0,
                "repository": "repo_a",
                "branch": "feat/clean",
                "base_revision": "abcdef123456",
                "path": "/var/run/virtuoso/worktrees/clean_1",
            },
            {
                "workspace_id": "ws_dirty_2",
                "task_id": "task_2",
                "attempt": 2,
                "status": "active",
                "git_status": "dirty",
                "changed_files": ["src/main.py", "tests/test_x.py"],
                "insertions": 42,
                "repository": "repo_a",
                "branch": "feat/dirty",
                "base_revision": "987654fedcba",
                "path": "/var/run/virtuoso/worktrees/dirty_2",
            },
        ]

    def test_worktree_panel_renders_clean_and_dirty(self):
        panel = WorktreePanel()
        panel.set_workspaces(self.sample_workspaces)

        self.assertEqual(panel.table.rowCount(), 2)
        self.assertIn("1 temiz", panel.lbl_title.text())
        self.assertIn("1 değişiklikli", panel.lbl_title.text())

        # Verify clean item
        item_clean = panel.table.item(0, 4)
        self.assertEqual(item_clean.text(), "✓ Clean")

        # Verify dirty item
        item_dirty = panel.table.item(1, 4)
        self.assertIn("Dirty", item_dirty.text())
        self.assertIn("2 dosya", item_dirty.text())

    def test_worktree_panel_cleanliness_filter(self):
        panel = WorktreePanel()
        panel.set_workspaces(self.sample_workspaces)

        # Filter clean only (index 1)
        panel.clean_filter_combo.setCurrentIndex(1)
        self.assertEqual(panel.table.rowCount(), 1)
        self.assertEqual(panel.table.item(0, 0).text(), "ws_clean_1")

        # Filter dirty only (index 2)
        panel.clean_filter_combo.setCurrentIndex(2)
        self.assertEqual(panel.table.rowCount(), 1)
        self.assertEqual(panel.table.item(0, 0).text(), "ws_dirty_2")

    def test_worktree_panel_read_only_safety_notice(self):
        panel = WorktreePanel()
        # Must clearly display read-only security notice
        self.assertIn("salt okunur", panel.lbl_safety_notice.text().lower())
        self.assertIn("shell komutu çalıştırılmaz", panel.lbl_safety_notice.text().lower())

    def test_worktree_panel_jump_navigation(self):
        panel = WorktreePanel()
        panel.set_workspaces(self.sample_workspaces)

        selected_tasks = []
        panel.task_selected.connect(selected_tasks.append)

        panel.table.selectRow(0)
        panel.btn_jump_to_task.click()
        self.assertEqual(selected_tasks, ["task_1"])


    def test_sync_target_button_rules(self):
        panel = WorktreePanel()
        self.addCleanup(dispose_widget, panel)
        emitted = []
        panel.sync_target_requested.connect(lambda: emitted.append(True))
        self.assertFalse(panel.btn_sync_target.isEnabled())
        self.assertIn("proje", panel.btn_sync_target.toolTip())
        panel.set_sync_project("proj1")
        self.assertTrue(panel.btn_sync_target.isEnabled())
        panel.btn_sync_target.click()
        self.assertEqual(emitted, [True])
        panel.set_sync_target_busy(True)
        self.assertFalse(panel.btn_sync_target.isEnabled())
        panel._on_sync_target_clicked()
        self.assertEqual(emitted, [True])
        panel.set_sync_target_busy(False)
        panel.set_connection_status(False, "kopuk")
        self.assertFalse(panel.btn_sync_target.isEnabled())
        panel.set_connection_status(True)
        self.assertTrue(panel.btn_sync_target.isEnabled())


class TestTargetSyncDialog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def state(self, **changes):
        value = {"branch": "master", "remote_name": "origin", "local_head": "a" * 40,
                 "remote_head": "b" * 40, "relation": "behind", "clean": True,
                 "changed": False, "can_fast_forward": True}
        value.update(changes)
        return value

    def test_only_a_clean_behind_branch_can_be_applied(self):
        dialog = TargetSyncDialog("proj<1>", self.state())
        self.addCleanup(dispose_widget, dialog)
        self.assertTrue(dialog.can_apply)
        self.assertTrue(dialog.btn_apply.isEnabled())
        self.assertEqual(dialog.expected_heads(), ("a" * 40, "b" * 40))
        for changes, text in (
            ({"relation": "diverged", "can_fast_forward": False}, "AYRILMA"),
            ({"clean": False, "can_fast_forward": False}, "temiz olmadığı"),
            ({"relation": "synchronized", "can_fast_forward": False}, "aynı"),
            ({"relation": "local_ahead", "can_fast_forward": False}, "remote'ta olmayan"),
            ({"relation": "weird"}, "belirlenemedi"),
        ):
            other = TargetSyncDialog("proj1", self.state(**changes))
            self.addCleanup(dispose_widget, other)
            self.assertFalse(other.btn_apply.isEnabled(), changes)
            self.assertIn(text, other.lbl_relation.text())


class TestDesktopPRReviewPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.sample_pr_data = {
            "project": "test-project",
            "provider_status": {
                "available": True,
                "message": "GitHub CLI kimlik doğrulandı.",
            },
            "pull_requests": [
                {
                    "pr_record_id": "pr_rec_1",
                    "delivery_id": "deliv_1",
                    "task_id": "task_1",
                    "remote_pr_number": 42,
                    "remote_pr_url": "https://github.com/itopall/virtuoso/pull/42",
                    "title": "Feature implementation for M2",
                    "source_branch": "feat/m2",
                    "target_branch": "master",
                    "status": "created",
                    "remote_state": "open",
                    "checks_state": "passing",
                    "created_by": "operator",
                    "created_at": "2026-11-04T12:00:00Z",
                    "expected_source_commit": "abcdef1234567890",
                }
            ],
            "reviews": [
                {
                    "review_id": "rev_001",
                    "task_id": "task_1",
                    "decision": "accepted",
                    "status": "accepted",
                    "reviewer": "operator",
                    "reviewer_type": "human",
                    "reason": "Kod standartlarına uygun ve testler geçti.",
                    "snapshot_commit": "1234567890abcdef",
                    "validation_summary": "10 test passed in 0.4s",
                    "created_at": "2026-11-04T12:05:00Z",
                }
            ],
        }

    def test_pr_panel_renders_pr_and_reviews(self):
        panel = PRReviewPanel()
        panel.set_pr_data(self.sample_pr_data)

        # Check provider banner
        self.assertIn("Aktif ve Kimlik Doğrulandı", panel.provider_banner.text())

        # Check PR table
        self.assertEqual(panel.pr_table.rowCount(), 1)
        self.assertIn("#42", panel.pr_table.item(0, 0).text())
        self.assertEqual(panel.pr_table.item(0, 1).text(), "Feature implementation for M2")

        # Check Reviews table
        self.assertEqual(panel.review_table.rowCount(), 1)
        self.assertEqual(panel.review_table.item(0, 0).text(), "rev_001")
        self.assertEqual(panel.review_table.item(0, 2).text(), "✓ Kabul")

    def test_pr_panel_honest_unavailable_state(self):
        panel = PRReviewPanel()
        unavailable_data = {
            "project": "offline-proj",
            "provider_status": {
                "available": False,
                "message": "GitHub PR entegrasyonu sistem ayarlarında devre dışı veya 'gh' bulunamadı.",
            },
            "pull_requests": [],
            "reviews": [],
        }
        panel.set_pr_data(unavailable_data)

        # Must display honest unavailable state without inventing fake PRs
        self.assertIn("Bağlanılamadı / Çevrimdışı", panel.provider_banner.text())
        self.assertEqual(panel.pr_table.rowCount(), 0)

    def test_pr_panel_security_barrier_no_auto_merge(self):
        panel = PRReviewPanel()
        # Security barrier: ensure no merge, publish, or deploy buttons exist
        for child in panel.findChildren(QPushButton):
            btn_text = child.text().lower()
            self.assertNotIn("merge", btn_text)
            self.assertNotIn("publish", btn_text)
            self.assertNotIn("deploy", btn_text)

    def test_pr_panel_jump_navigation(self):
        panel = PRReviewPanel()
        panel.set_pr_data(self.sample_pr_data)

        selected_tasks = []
        panel.task_selected.connect(selected_tasks.append)

        # Select PR row
        panel.pr_table.selectRow(0)
        self.assertTrue(panel.btn_jump_to_task.isEnabled())
        panel.btn_jump_to_task.click()

        self.assertEqual(selected_tasks, ["task_1"])

    def test_repeated_refresh_lifecycle_and_refcount_stability(self):
        panel = PRReviewPanel()
        data = dict(self.sample_pr_data)

        # Verify that repeated refreshes do not crash or deallocate None
        for i in range(120):
            panel.set_pr_data(data)
            panel.pr_table.selectRow(0)
            panel.review_table.selectRow(0)
            panel.clear_task_filter()
            panel.filter_by_task("task_1")

        self.assertEqual(panel.pr_table.rowCount(), 1)
        self.assertEqual(panel.review_table.rowCount(), 1)
        self.assertTrue(panel.btn_jump_to_task.isEnabled())

    def test_empty_records_and_transitions(self):
        panel = PRReviewPanel()
        # Start populated
        panel.set_pr_data(self.sample_pr_data)
        panel.pr_table.selectRow(0)
        panel.review_table.selectRow(0)
        self.assertTrue(panel.btn_jump_to_task.isEnabled())

        # Transition to completely empty
        empty_data = {"pull_requests": [], "reviews": [], "provider_status": {"available": True}}
        panel.set_pr_data(empty_data)
        self.assertEqual(panel.pr_table.rowCount(), 0)
        self.assertEqual(panel.review_table.rowCount(), 0)
        self.assertFalse(panel.btn_jump_to_task.isEnabled())
        self.assertEqual(panel.lbl_pr_details.text(), "Detay için bir PR seçin.")
        self.assertEqual(panel.review_reason_box.toPlainText(), "")

        # Transition to None / empty dict
        panel.set_pr_data({})
        self.assertEqual(panel.pr_table.rowCount(), 0)
        self.assertEqual(panel.review_table.rowCount(), 0)
        self.assertFalse(panel.btn_jump_to_task.isEnabled())

        # Transition back to populated
        panel.set_pr_data(self.sample_pr_data)
        self.assertEqual(panel.pr_table.rowCount(), 1)
        self.assertEqual(panel.review_table.rowCount(), 1)

    def test_selection_change_and_preservation_across_refresh(self):
        panel = PRReviewPanel()
        multi_pr_data = {
            "pull_requests": [
                {"pr_record_id": "pr_1", "remote_pr_number": 101, "title": "PR 101", "task_id": "t1"},
                {"pr_record_id": "pr_2", "remote_pr_number": 102, "title": "PR 102", "task_id": "t2"},
            ],
            "reviews": [
                {"review_id": "rev_1", "task_id": "t1", "decision": "accepted", "reason": "OK 1"},
                {"review_id": "rev_2", "task_id": "t2", "decision": "rework", "reason": "Fix 2"},
            ],
            "provider_status": {"available": True, "message": "OK"},
        }
        panel.set_pr_data(multi_pr_data)

        # Select second row
        panel.pr_table.selectRow(1)
        panel.review_table.selectRow(1)
        self.assertIn("PR: #102", panel.lbl_pr_details.text())
        self.assertIn("Fix 2", panel.review_reason_box.toPlainText())

        # Refresh with an extra item added to the front
        updated_data = {
            "pull_requests": [
                {"pr_record_id": "pr_0", "remote_pr_number": 100, "title": "PR 100", "task_id": "t0"},
                {"pr_record_id": "pr_1", "remote_pr_number": 101, "title": "PR 101", "task_id": "t1"},
                {"pr_record_id": "pr_2", "remote_pr_number": 102, "title": "PR 102", "task_id": "t2"},
            ],
            "reviews": [
                {"review_id": "rev_0", "task_id": "t0", "decision": "pending", "reason": "Wait 0"},
                {"review_id": "rev_1", "task_id": "t1", "decision": "accepted", "reason": "OK 1"},
                {"review_id": "rev_2", "task_id": "t2", "decision": "rework", "reason": "Fix 2"},
            ],
            "provider_status": {"available": True, "message": "OK"},
        }
        panel.set_pr_data(updated_data)

        # Selected items must be preserved (now at index 2)
        selected_pr_rows = panel.pr_table.selectionModel().selectedRows()
        self.assertEqual(len(selected_pr_rows), 1)
        self.assertEqual(selected_pr_rows[0].row(), 2)
        self.assertIn("PR: #102", panel.lbl_pr_details.text())

        selected_rev_rows = panel.review_table.selectionModel().selectedRows()
        self.assertEqual(len(selected_rev_rows), 1)
        self.assertEqual(selected_rev_rows[0].row(), 2)
        self.assertIn("Fix 2", panel.review_reason_box.toPlainText())

    def test_connection_loss_and_recovery_preserves_state(self):
        panel = PRReviewPanel()
        panel.set_pr_data(self.sample_pr_data)
        panel.pr_table.selectRow(0)

        # Connection drops
        panel.set_connection_status(False, message="Sunucuya erişilemiyor")
        self.assertIn("Sunucuya erişilemiyor", panel.provider_banner.text())
        # Tables and selection still preserved
        self.assertEqual(panel.pr_table.rowCount(), 1)
        self.assertIn("PR: #42", panel.lbl_pr_details.text())

        # Connection restored
        panel.set_connection_status(True)
        panel.set_pr_data(self.sample_pr_data)
        self.assertEqual(panel.pr_table.rowCount(), 1)
        self.assertIn("PR: #42", panel.lbl_pr_details.text())


    def _ci_data(self, **changes):
        data = dict(self.sample_pr_data)
        pr = dict(data["pull_requests"][0])
        pr["checks_state"] = "failure"
        pr["checks"] = [
            {"name": "unit tests", "workflow": "CI", "outcome": "failure", "state": "failure",
             "url": "https://github.com/itopall/virtuoso/actions/runs/1"},
            {"name": "lint", "workflow": "", "outcome": "success", "state": "", "url": None},
        ]
        pr.update(changes)
        data["pull_requests"] = [pr]
        data["can_refresh_pull_requests"] = True
        return data

    def test_ci_refresh_state_rules(self):
        created = {"status": "created", "remote_pr_number": 4}
        self.assertTrue(ci_refresh_state(created, connected=True, allowed=True)[0])
        for pr, connected, allowed in (
            (created, False, True), (created, True, False), (None, True, True),
            ({"status": "ready", "remote_pr_number": 4}, True, True),
            ({"status": "created"}, True, True),
        ):
            enabled, tip = ci_refresh_state(pr, connected=connected, allowed=allowed)
            self.assertFalse(enabled)
            self.assertTrue(tip)

    def test_ci_checks_and_refresh_button(self):
        panel = PRReviewPanel()
        self.addCleanup(dispose_widget, panel)
        self.assertFalse(panel.btn_refresh_ci.isEnabled())
        self.assertEqual(panel.checks_table.rowCount(), 0)
        panel.set_pr_data(self._ci_data())
        self.assertFalse(panel.btn_refresh_ci.isEnabled())
        panel.pr_table.selectRow(0)
        self.assertEqual(panel.checks_table.rowCount(), 2)
        self.assertEqual(panel.checks_table.item(0, 0).text(), "unit tests")
        self.assertIn("Başarısız", panel.checks_table.item(0, 2).text())
        self.assertIn("actions/runs/1", panel.checks_table.item(0, 3).text())
        self.assertEqual(panel.checks_table.item(1, 3).text(), "-")
        self.assertIn("2 check", panel.lbl_checks.text())
        self.assertTrue(panel.btn_refresh_ci.isEnabled())

        emitted = []
        panel.ci_refresh_requested.connect(emitted.append)
        panel.btn_refresh_ci.click()
        self.assertEqual(emitted, ["pr_rec_1"])

        panel.set_ci_refresh_busy("pr_rec_1")
        self.assertFalse(panel.btn_refresh_ci.isEnabled())
        self.assertEqual(panel.btn_refresh_ci.text(), "Yenileniyor...")
        panel._on_refresh_ci_clicked()
        self.assertEqual(emitted, ["pr_rec_1"])
        panel.set_ci_refresh_busy(None)
        self.assertTrue(panel.btn_refresh_ci.isEnabled())

        panel.set_connection_status(False)
        self.assertFalse(panel.btn_refresh_ci.isEnabled())
        panel.set_connection_status(True)
        self.assertTrue(panel.btn_refresh_ci.isEnabled())

        no_permission = self._ci_data()
        no_permission["can_refresh_pull_requests"] = False
        panel.set_pr_data(no_permission)
        self.assertFalse(panel.btn_refresh_ci.isEnabled())
        panel.set_pr_data(self._ci_data(status="ready", checks=[]))
        self.assertFalse(panel.btn_refresh_ci.isEnabled())
        self.assertIn("check kaydı yok", panel.lbl_checks.text())
        panel._on_refresh_ci_clicked()
        self.assertEqual(emitted, ["pr_rec_1"])
        panel.pr_table.clearSelection()
        self.assertIn("bir PR seçin", panel.lbl_checks.text())


class TestDesktopMainWindowM2Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.mock_client = MagicMock(spec=DesktopApiClient)
        self.mock_client.is_uds = False
        self.mock_client.base_url = "http://127.0.0.1:8000"
        self.mock_client.socket_path = None

        self.mock_client.health.return_value = {"status": "ok"}
        self.mock_client.list_projects.return_value = ["proj1"]
        self.mock_client.list_tasks.return_value = [
            {
                "state": {
                    "id": "task_m2_1",
                    "project": "proj1",
                    "status": "running",
                    "agent": "codex",
                    "attempt": 1,
                }
            }
        ]
        self.mock_client.get_project_dag.return_value = {
            "project": "proj1",
            "nodes": [{"node_id": "task_m2_1", "task_id": "task_m2_1", "status": "running"}],
            "edges": [],
        }
        self.mock_client.list_sessions.return_value = {
            "sessions": [
                {
                    "session_id": "run_99",
                    "run_id": "run_99",
                    "task_id": "task_m2_1",
                    "project": "proj1",
                    "agent": "codex",
                    "attempt": 1,
                    "status": "running",
                    "is_active": True,
                    "workspace_id": "ws_99",
                }
            ],
            "total": 1,
        }
        self.mock_client.list_workspaces.return_value = [
            {
                "workspace_id": "ws_99",
                "task_id": "task_m2_1",
                "attempt": 1,
                "status": "ready",
                "git_status": "clean",
                "repository": "proj1",
                "branch": "feat/m2",
                "base_revision": "abc1234",
                "path": "/worktrees/ws_99",
            }
        ]
        self.mock_client.get_project_prs_and_reviews.return_value = {
            "project": "proj1",
            "provider_status": {"available": False, "message": "gh disabled"},
            "pull_requests": [],
            "reviews": [],
        }

    def test_main_window_has_four_operator_tabs(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)

        self.assertGreaterEqual(window.center_tabs.count(), 4)
        self.assertIn("DAG", window.center_tabs.tabText(0))
        self.assertIn("Ajan Oturumları", window.center_tabs.tabText(1))
        self.assertIn("Worktree Yönetimi", window.center_tabs.tabText(2))
        self.assertIn("PR && İnceleme", window.center_tabs.tabText(3))

    def _drain_sync(self, window):
        for _ in range(3):
            window.thread_pool.waitForDone(5000)
            self.app.processEvents()

    def _drain(self, window):
        for _ in range(3):
            window.thread_pool.waitForDone(5000)
            self.app.processEvents()

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    @patch("virtuoso.ui.desktop.main_window.TargetSyncDialog")
    def test_main_window_target_sync_flow(self, mock_dialog, mock_critical):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        messages = []
        window.status_bar.showMessage = lambda text, *args: messages.append(text)
        window.selected_project = "proj1"
        window.worktree_panel.set_sync_project("proj1")
        preview = {"branch": "master", "relation": "behind", "local_head": "a" * 40,
                   "remote_head": "b" * 40, "clean": True, "can_fast_forward": True}
        self.mock_client.preview_target_sync.return_value = preview
        self.mock_client.sync_target.return_value = {
            "branch": "master", "changed": True, "local_head": "b" * 40, "relation": "synchronized",
        }
        dialog = mock_dialog.return_value
        dialog.exec.return_value = QDialog.Accepted
        dialog.can_apply = True
        dialog.expected_heads.return_value = ("a" * 40, "b" * 40)

        window.worktree_panel.btn_sync_target.click()
        self._drain_sync(window)
        self.mock_client.preview_target_sync.assert_called_once_with("proj1")
        mock_dialog.assert_called_once()
        self.assertEqual(mock_dialog.call_args[0][:2], ("proj1", preview))
        self.mock_client.sync_target.assert_called_once_with("proj1", "a" * 40, "b" * 40)
        self.assertTrue(any("fast-forward edildi" in text for text in messages))
        self.assertTrue(window.worktree_panel.btn_sync_target.isEnabled())

        # Cancelled or not applicable: nothing is changed.
        self.mock_client.sync_target.reset_mock()
        dialog.exec.return_value = QDialog.Rejected
        window.worktree_panel.btn_sync_target.click()
        self._drain_sync(window)
        dialog.exec.return_value = QDialog.Accepted
        dialog.can_apply = False
        window.worktree_panel.btn_sync_target.click()
        self._drain_sync(window)
        self.mock_client.sync_target.assert_not_called()

        # Up to date result.
        dialog.can_apply = True
        self.mock_client.sync_target.return_value = {"branch": "master", "changed": False,
                                                      "relation": "local_ahead"}
        window.worktree_panel.btn_sync_target.click()
        self._drain_sync(window)
        self.assertTrue(any("zaten güncel" in text for text in messages))

        # Refusal is shown redacted and the button comes back.
        secret = "ghp_" + "Z" * 36
        self.mock_client.sync_target.side_effect = ApiError(409, f"target_sync_diverged {secret}")
        window.worktree_panel.btn_sync_target.click()
        self._drain_sync(window)
        mock_critical.assert_called_once()
        self.assertIn("target_sync_diverged", mock_critical.call_args[0][2])
        self.assertNotIn(secret, mock_critical.call_args[0][2])
        self.assertTrue(window.worktree_panel.btn_sync_target.isEnabled())

        # Another project selected before the preview returns: no dialog.
        mock_dialog.reset_mock()
        window._on_target_sync_preview("proj-other", preview)
        mock_dialog.assert_not_called()
        window.selected_project = None
        self.mock_client.preview_target_sync.reset_mock()
        window._preview_target_sync()
        self.mock_client.preview_target_sync.assert_not_called()

    @patch("virtuoso.ui.desktop.main_window.QMessageBox.critical")
    def test_main_window_refreshes_pull_request_ci(self, mock_critical):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.selected_project = "proj1"
        pr_data = {
            "provider_status": {"available": True},
            "can_refresh_pull_requests": True,
            "pull_requests": [{"pr_record_id": "pr_rec_1", "remote_pr_number": 42,
                               "status": "created", "checks_state": "pending"}],
            "reviews": [],
        }
        # refresh_all after a refresh reloads the same PR; the selection is kept.
        self.mock_client.get_project_prs_and_reviews.return_value = pr_data
        window.pr_panel.set_pr_data(pr_data)
        window.pr_panel.pr_table.selectRow(0)
        messages = []
        window.status_bar.showMessage = lambda text, *args: messages.append(text)
        self.mock_client.refresh_pull_request.return_value = {
            "pr_record_id": "pr_rec_1", "remote_state": "open",
            "checks_state": "success", "checks_count": 3,
        }
        window.pr_panel.btn_refresh_ci.click()
        self._drain(window)
        self.mock_client.refresh_pull_request.assert_called_once_with("proj1", "pr_rec_1")
        ci_message = next(text for text in messages if text.startswith("PR CI durumu"))
        self.assertIn("success", ci_message)
        self.assertIn("3 check", ci_message)
        self.assertTrue(window.pr_panel.btn_refresh_ci.isEnabled())

        secret = "ghp_" + "K" * 36
        self.mock_client.refresh_pull_request.side_effect = ApiError(409, f"github_auth_unavailable {secret}")
        window.pr_panel.btn_refresh_ci.click()
        self._drain(window)
        mock_critical.assert_called_once()
        self.assertIn("github_auth_unavailable", mock_critical.call_args[0][2])
        self.assertNotIn(secret, mock_critical.call_args[0][2])
        self.assertTrue(window.pr_panel.btn_refresh_ci.isEnabled())

        # A PR that is no longer selected is not refreshed.
        self.mock_client.refresh_pull_request.reset_mock()
        window._refresh_pull_request_ci("pr_other")
        window.selected_project = None
        window._refresh_pull_request_ci("pr_rec_1")
        self._drain(window)
        self.mock_client.refresh_pull_request.assert_not_called()

    def test_main_window_quick_jump_navigation(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.selected_project = "proj1"
        window.selected_task_id = "task_m2_1"

        # Jump to session tab
        window._jump_to_current_session()
        self.assertEqual(window.center_tabs.currentIndex(), 1)
        self.assertEqual(window.sessions_panel.selected_task_id, "task_m2_1")

        # Jump to worktree tab
        window._jump_to_current_worktree()
        self.assertEqual(window.center_tabs.currentIndex(), 2)
        self.assertEqual(window.worktree_panel.selected_task_id, "task_m2_1")

        # Jump to PR tab
        window._jump_to_current_pr()
        self.assertEqual(window.center_tabs.currentIndex(), 3)
        self.assertEqual(window.pr_panel.selected_task_id, "task_m2_1")

    def test_universal_jump_synchronizes_all_views(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.projects = ["proj1"]
        window.tasks_cache = [{"state": {"id": "task_m2_1", "project": "proj1", "status": "running"}}]
        window._populate_tree()

        with patch.object(window, "_async_load_task_detail") as mock_load:
            window._on_jump_to_task("task_m2_1")
            self.assertEqual(window.selected_task_id, "task_m2_1")
            self.assertEqual(window.sessions_panel.selected_task_id, "task_m2_1")
            self.assertEqual(window.worktree_panel.selected_task_id, "task_m2_1")
            self.assertEqual(window.pr_panel.selected_task_id, "task_m2_1")
            self.assertTrue(window.btn_nav_session.isEnabled())
            mock_load.assert_called_once_with("proj1", "task_m2_1")

    def test_polling_backpressure_prevents_overlapping_fetches(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)

        # Set in_progress to True (simulating an ongoing slow fetch)
        window._fetch_in_progress = True
        init_gen = window._refresh_generation

        # Call fetch again while previous is still running
        window._async_fetch_data()

        # Invariant: Must skip without bumping generation or spawning a concurrent worker
        self.assertEqual(window._refresh_generation, init_gen)

    def test_stale_async_response_discarded_across_rapid_switch(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)

        window._task_request_id = 1
        stale_detail = {"state": {"id": "task_slow", "project": "proj1", "status": "failed"}}
        stale_logs = {"content": "Stale output", "returned_lines": 1}

        # User clicked fast to request 2
        window._task_request_id = 2
        fresh_detail = {"state": {"id": "task_fast", "project": "proj1", "status": "running"}}
        fresh_logs = {"content": "Fresh output", "returned_lines": 1}

        # Request 2 returns first
        window._handle_task_detail_loaded((fresh_detail, fresh_logs, "proj1", "task_fast", 2))
        self.assertEqual(window.lbl_task_id.text(), "task_fast")

        # Now slow request 1 arrives
        window._handle_task_detail_loaded((stale_detail, stale_logs, "proj1", "task_slow", 1))

        # Stale must be dropped
        self.assertEqual(window.lbl_task_id.text(), "task_fast")
        self.assertIn("Fresh output", window.log_text_edit.toPlainText())

    def test_main_window_server_side_sessions_navigation_and_params(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.selected_project = "proj1"

        # Verify that _async_fetch_data passes page_size and offset
        with patch.object(window.thread_pool, "start"):
            window._async_fetch_data()
            self.assertTrue(window._fetch_in_progress)

        # Trigger on_sessions_page_requested directly
        with patch.object(window.client, "list_sessions") as mock_list_sess:
            mock_list_sess.return_value = {
                "sessions": [{"session_id": "s_50", "run_id": "s_50", "task_id": "t1", "agent": "codex", "is_active": False}],
                "total": 120,
                "offset": 50,
                "limit": 50,
            }
            window._on_sessions_page_requested(offset=50, limit=50)

    def test_worktree_403_error_preserves_cache_and_shows_honest_error(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.selected_project = "proj1"

        # Pre-seed cached worktree
        initial_ws = [
            {
                "workspace_id": "ws_cached_1",
                "task_id": "task_cached",
                "attempt": 1,
                "status": "ready",
                "git_status": "clean",
                "repository": "proj1",
                "branch": "feat/cached",
                "base_revision": "abc1234",
                "path": "/worktrees/ws_cached_1",
            }
        ]
        window.worktree_panel.set_workspaces(initial_ws)
        self.assertEqual(window.worktree_panel.table.rowCount(), 1)
        self.assertFalse(window.worktree_panel.disconnect_banner.isVisible())

        # Simulate fetch returning a 403 Forbidden error for workspaces
        err_msg = "Yetki Hatası (403): Worktree görüntüleme yetkiniz yok (Forbidden: missing workspace_read capability)"
        fake_fetch_result = (
            {"status": "ok"},
            ["proj1"],
            [],
            {},
            {"sessions": [], "total": 0},
            None,  # workspaces_data is None
            {},
            window._refresh_generation,
            "proj1",
            err_msg,  # workspaces_error
            None,
        )

        window._handle_fetch_success(fake_fetch_result, silent=True)

        # 1. Honest error visibility
        self.assertFalse(window.worktree_panel.disconnect_banner.isHidden())
        self.assertIn("Yetki Hatası (403)", window.worktree_panel.disconnect_banner.text())
        self.assertIn("Forbidden", window.worktree_panel.disconnect_banner.text())
        self.assertFalse(window.worktree_panel.is_connected)

        # 2. Cache preservation invariant: the previous worktree must NOT be wiped
        self.assertEqual(window.worktree_panel.table.rowCount(), 1)
        self.assertEqual(window.worktree_panel.table.item(0, 0).text(), "ws_cached_1")

    def test_sessions_403_error_preserves_cache_and_shows_honest_error(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.selected_project = "proj1"

        # Pre-seed cached session
        initial_sess = [
            {
                "session_id": "run_cached_1",
                "run_id": "run_cached_1",
                "task_id": "task_cached",
                "project": "proj1",
                "agent": "codex",
                "attempt": 1,
                "status": "running",
                "is_active": True,
            }
        ]
        window.sessions_panel.set_sessions(initial_sess)
        self.assertEqual(window.sessions_panel.table.rowCount(), 1)
        self.assertFalse(window.sessions_panel.disconnect_banner.isVisible())

        # Simulate fetch returning a 403 Forbidden error for sessions
        err_msg = "Yetki Hatası (403): Oturum görüntüleme yetkiniz yok (Forbidden: missing task_read capability)"
        fake_fetch_result = (
            {"status": "ok"},
            ["proj1"],
            [],
            {},
            None,  # sessions_data is None
            [],
            {},
            window._refresh_generation,
            "proj1",
            None,
            err_msg,  # sessions_error
        )

        window._handle_fetch_success(fake_fetch_result, silent=True)

        # 1. Honest error visibility
        self.assertFalse(window.sessions_panel.disconnect_banner.isHidden())
        self.assertIn("Yetki Hatası (403)", window.sessions_panel.disconnect_banner.text())
        self.assertFalse(window.sessions_panel.is_connected)

        # 2. Cache preservation invariant
        self.assertEqual(window.sessions_panel.table.rowCount(), 1)
        self.assertEqual(window.sessions_panel.table.item(0, 1).text(), "codex")

    def test_stale_prevention_on_rapid_project_and_page_switch(self):
        window = VirtuosoMainWindow(api_client=self.mock_client, refresh_interval_ms=0, auto_fetch=False)
        self.addCleanup(dispose_widget, window)
        window.selected_project = "proj_A"

        # Generation 1 started for proj_A
        window._refresh_generation = 1

        # User rapidly switched to proj_B
        window.selected_project = "proj_B"
        window._refresh_generation = 2

        # A delayed response from proj_A arrives with generation 1
        stale_proj_a_result = (
            {"status": "ok"},
            ["proj_A", "proj_B"],
            [],
            {},
            {"sessions": [{"session_id": "run_stale_a", "run_id": "run_stale_a", "task_id": "task_a", "agent": "claude"}], "total": 1},
            [],
            {},
            1,  # gen_id = 1 (stale)
            "proj_A",  # fetch_proj = proj_A (stale)
            None,
            None,
        )

        window._handle_fetch_success(stale_proj_a_result, silent=True)

        # Stale response must be discarded completely
        self.assertEqual(window.sessions_panel.table.rowCount(), 0)

        # Test stale page fetch response
        window._sessions_fetch_generation = 2
        # A delayed page fetch arrives for generation 1
        window._async_fetch_sessions(offset=50, limit=50)
        # Bumping generation simulates a second rapid page navigation
        window._sessions_fetch_generation = 3


class TestBackendM2Endpoints(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.projects_dir = self.root / "projects"
        self.projects_dir.mkdir()

        self.project_name = "test_m2_proj"

        self.settings = Settings(
            repository_root=self.root,
            projects_root=self.projects_dir,
            agent_config=default_agent_config_path(),
            plugin_root=self.root / "plugins",
            web_principal="operator:local",
        )
        self.auth_store = bootstrap_authorization_policy(
            web_principal_id="operator:local",
            telegram_user_id=0,
        )
        self.coord = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects_dir,
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
            authorization=AuthorizationService(self.auth_store),
        )

        self.project = ProjectStore.from_name(self.projects_dir, self.project_name)
        self.project.initialize()
        self.task_store = TaskStore(self.project)
        self.ws_store = WorkspaceStore(self.project)
        self.review_store = ReviewStore(self.project)

        self.operator = Principal(
            "operator:local",
            PrincipalType.OPERATOR,
            "Local Operator",
            PrincipalSource.WEB,
            True,
        )
        self.unauthorized_user = Principal(
            "agent:stranger",
            PrincipalType.AGENT,
            "Stranger Agent",
            PrincipalSource.AGENT,
            True,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_list_agent_sessions_authorization_and_data(self):
        # Create a task with a run and an attempt
        self.task_store.create_task("# Alpha Task", agent="codex", task_id="task_alpha")
        self.task_store.begin_attempt("task_alpha", "codex")

        # Add a run via canonical begin_run
        run_id = "run_" + "1" * 32
        self.task_store.begin_run(
            task_id="task_alpha",
            agent="codex",
            run_id=run_id,
            workspace_id="ws_alpha_1",
            workspace_path="/var/tmp/wt_alpha",
        )

        # Authorized operator query
        result = self.coord.list_agent_sessions(self.project_name, principal=self.operator)
        self.assertEqual(result["total"], 1)
        sess = result["sessions"][0]
        self.assertEqual(sess["task_id"], "task_alpha")
        self.assertEqual(sess["run_id"], run_id)
        self.assertEqual(sess["agent"], "codex")
        self.assertTrue(sess["is_active"])

        # Unauthorized query must raise AuthorizationDenied
        with self.assertRaises(AuthorizationDenied):
            self.coord.list_agent_sessions(self.project_name, principal=self.unauthorized_user)

    def test_list_workspaces_task_filter(self):
        self.task_store.create_task("# Task 1", task_id="task_1")
        self.task_store.create_task("# Task 2", task_id="task_2")

        ws1_id = "workspace_" + "1" * 32
        ws2_id = "workspace_" + "2" * 32

        # Create two workspace records
        ws1 = WorkspaceState(
            schema_version=1,
            workspace_id=ws1_id,
            project=self.project_name,
            task_id="task_1",
            attempt=1,
            repository=self.project_name,
            path="/tmp/wt1",
            branch="feat/1",
            base_revision="base1",
            created_at="2026-11-04T10:00:00Z",
            status=WorkspaceStatus.READY,
        )
        ws2 = WorkspaceState(
            schema_version=1,
            workspace_id=ws2_id,
            project=self.project_name,
            task_id="task_2",
            attempt=1,
            repository=self.project_name,
            path="/tmp/wt2",
            branch="feat/2",
            base_revision="base2",
            created_at="2026-11-04T11:00:00Z",
            status=WorkspaceStatus.READY,
        )
        self.ws_store.create(ws1)
        self.ws_store.create(ws2)

        # All workspaces
        all_ws = self.coord.list_workspaces(self.project_name)
        self.assertEqual(len(all_ws), 2)

        # Filtered by task_1
        task1_ws = self.coord.list_workspaces(self.project_name, task_id="task_1")
        self.assertEqual(len(task1_ws), 1)
        self.assertEqual(task1_ws[0].workspace_id, ws1_id)

    def test_get_project_pr_and_reviews_honest_offline_state(self):
        # Create a task and a review record
        self.task_store.create_task("# Review Task", agent="claude", task_id="task_rev_1")
        rev = ReviewRecord(
            schema_version=1,
            review_id="review_1",
            task_id="task_rev_1",
            workspace_id="ws_rev_1",
            workspace_generation=1,
            status=ReviewStatus.ACCEPTED,
            reviewer_type="human",
            reviewer="operator",
            created_at="2026-11-04T12:00:00Z",
            decision="accepted",
            reason="Secret token ghp_12345678901234567890 should be redacted",
        )
        self.review_store.create(rev)

        result = self.coord.get_project_pr_and_reviews(self.project_name, principal=self.operator)

        # Check honest provider status (github pr disabled by default in test settings)
        self.assertFalse(result["provider_status"]["available"])
        self.assertIn("github_pr_disabled", result["provider_status"]["reason"])

        # Check canonical review is present and secret is redacted
        self.assertEqual(len(result["reviews"]), 1)
        self.assertEqual(result["reviews"][0]["review_id"], "review_1")
        self.assertNotIn("ghp_12345678901234567890", result["reviews"][0]["reason"])
        self.assertIn("[REDACTED]", result["reviews"][0]["reason"])

    def test_pull_request_listing_has_bounded_redacted_checks(self):
        from virtuoso.core.remote_delivery import (
            PullRequestRecord, PullRequestStatus, RemoteCheck,
        )
        from virtuoso.storage.remote_delivery_store import RemoteDeliveryStore

        RemoteDeliveryStore(self.project).create_pr(PullRequestRecord(
            1, "pr_" + "1" * 24, "delivery_1", "fake", "github.com/acme/demo",
            "virtuoso/feature", "main", "Title", "Body", PullRequestStatus.CREATED,
            "operator:local", "2026-11-04T12:00:00Z", "a" * 40, remote_pr_number=7,
            checks=(
                RemoteCheck("token ghp_12345678901234567890 leak", "failure", "failure", "CI",
                            "https://github.com/acme/demo/actions/runs/1"),
                RemoteCheck("lint", "success", "success", "", "javascript:alert(1)"),
            ),
        ))
        result = self.coord.get_project_pr_and_reviews(self.project_name, principal=self.operator)
        checks = result["pull_requests"][0]["checks"]
        self.assertEqual(len(checks), 2)
        self.assertNotIn("ghp_12345678901234567890", checks[0]["name"])
        self.assertEqual(checks[0]["url"], "https://github.com/acme/demo/actions/runs/1")
        self.assertIsNone(checks[1]["url"])
        self.assertEqual(checks[1]["outcome"], "success")
        self.assertTrue(result["can_refresh_pull_requests"])

    def test_web_gateway_sessions_and_pull_requests_endpoints(self):
        app = create_app(settings=self.settings, service=self.coord)

        from fastapi.testclient import TestClient
        client = TestClient(app)

        # GET /sessions
        resp = client.get("/sessions", params={"project": self.project_name})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("sessions", resp.json())

        # GET /workspaces
        resp = client.get("/workspaces", params={"project": self.project_name})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("workspaces", resp.json())

        # GET /projects/{project}/pull-requests
        resp = client.get(f"/projects/{self.project_name}/pull-requests")
        self.assertEqual(resp.status_code, 200)
        pr_json = resp.json()
        self.assertIn("provider_status", pr_json)
        self.assertIn("reviews", pr_json)
        self.assertFalse(pr_json["provider_status"]["available"])


if __name__ == "__main__":
    unittest.main()
