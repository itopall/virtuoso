"""Tests for Virtuoso Desktop V2 — Review Studio."""

import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from virtuoso.ui.desktop.pr_review_view import PRReviewPanel
from virtuoso.ui.desktop.reviews_view import (
    DiffFile,
    DiffHunk,
    DiffLine,
    DiffParser,
    DiffSideBySideTable,
    DiffUnifiedTable,
    ReviewStudioPanel,
    ReviewsView,
)

SAMPLE_UNIFIED_DIFF = """diff --git a/virtuoso/core/scheduler.py b/virtuoso/core/scheduler.py
index 1234567..89abcde 100644
--- a/virtuoso/core/scheduler.py
+++ b/virtuoso/core/scheduler.py
@@ -10,4 +10,5 @@ def schedule():
     validate()
-    old_dispatch()
+    new_dispatch()
+    notify_subscribers()
     return True
diff --git a/tests/test_agent.py b/tests/test_agent.py
new file mode 100644
index 0000000..abcdef1
--- /dev/null
+++ b/tests/test_agent.py
@@ -0,0 +1,3 @@
+def test_codex_run():
+    assert True
+
diff --git a/legacy/deprecated.py b/legacy/deprecated.py
deleted file mode 100644
index abc1234..0000000
--- a/legacy/deprecated.py
+++ /dev/null
@@ -1,2 +0,0 @@
-def legacy():
-    pass
diff --git a/assets/icon.png b/assets/icon.png
new file mode 100644
index 0000000..9876543
Binary files /dev/null and b/assets/icon.png differ
"""


class TestDiffParser(unittest.TestCase):
    """Test Git diff parsing, hunks, alignment, and safe fallbacks."""

    def test_parse_multi_file_patch(self):
        files, is_truncated = DiffParser.parse(SAMPLE_UNIFIED_DIFF)
        self.assertFalse(is_truncated)
        self.assertEqual(len(files), 4)

        # File 1: Modified
        f1 = files[0]
        self.assertEqual(f1.path, "virtuoso/core/scheduler.py")
        self.assertEqual(f1.status, "modified")
        self.assertFalse(f1.is_binary)
        self.assertEqual(f1.insertions, 2)
        self.assertEqual(f1.deletions, 1)
        self.assertEqual(len(f1.hunks), 1)

        # File 2: Added
        f2 = files[1]
        self.assertEqual(f2.path, "tests/test_agent.py")
        self.assertEqual(f2.status, "added")
        self.assertFalse(f2.is_binary)
        self.assertEqual(f2.insertions, 3)
        self.assertEqual(f2.deletions, 0)

        # File 3: Deleted
        f3 = files[2]
        self.assertEqual(f3.path, "legacy/deprecated.py")
        self.assertEqual(f3.status, "deleted")
        self.assertFalse(f3.is_binary)
        self.assertEqual(f3.insertions, 0)
        self.assertEqual(f3.deletions, 2)

        # File 4: Binary
        f4 = files[3]
        self.assertEqual(f4.path, "assets/icon.png")
        self.assertTrue(f4.is_binary)

    def test_parse_empty_diff(self):
        files, is_truncated = DiffParser.parse("")
        self.assertEqual(files, [])
        self.assertFalse(is_truncated)

        files, is_truncated = DiffParser.parse("   \n\n  ")
        self.assertEqual(files, [])
        self.assertFalse(is_truncated)

    def test_parse_truncated_diff(self):
        patch_with_tag = SAMPLE_UNIFIED_DIFF + "\n\n[DIFF TRUNCATED]"
        files, is_truncated = DiffParser.parse(patch_with_tag)
        self.assertTrue(is_truncated)
        self.assertGreaterEqual(len(files), 1)


class TestReviewStudioUI(unittest.TestCase):
    """Test ReviewStudioPanel and ReviewsView UI widgets."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.pr_panel = PRReviewPanel()
        self.reviews_view = ReviewsView(pr_panel=self.pr_panel)
        self.studio_panel = self.reviews_view.studio_panel

    def tearDown(self):
        self.reviews_view.deleteLater()

    def test_initial_state_empty(self):
        self.assertFalse(self.reviews_view.btn_accept.isEnabled())
        self.assertFalse(self.reviews_view.btn_rework.isEnabled())
        self.assertFalse(self.reviews_view.btn_reject.isEnabled())
        self.assertFalse(self.reviews_view.btn_publish.isEnabled())
        self.assertIn("Bekleniyor", self.reviews_view.lbl_review_info.text())
        self.assertEqual(self.studio_panel.diff_stack.currentIndex(), 3)  # Empty Card

    def test_load_task_review_populates_files_and_diff(self):
        task_detail = {
            "state": {
                "id": "task_codex_1",
                "project": "demo_project",
                "status": "review_pending",
            },
            "workspace": {
                "workspace_id": "ws_101",
                "snapshot_commit": "abcdef0123456789",
                "base_revision": "master_rev",
                "branch": "task/codex-1",
            },
            "validation": {
                "status": "passed",
                "checks": [
                    {"name": "lint", "status": "passed", "exit_code": 0},
                    {"name": "unit_tests", "status": "passed", "exit_code": 0},
                ],
            },
        }

        self.reviews_view.load_task_review(task_detail, SAMPLE_UNIFIED_DIFF)

        # Verify buttons enabled for review_pending
        self.assertTrue(self.reviews_view.btn_accept.isEnabled())
        self.assertTrue(self.reviews_view.btn_rework.isEnabled())
        self.assertTrue(self.reviews_view.btn_reject.isEnabled())
        self.assertTrue(self.reviews_view.btn_publish.isEnabled())
        self.assertIn("task_codex_1", self.reviews_view.lbl_review_info.text())

        # Verify Validation and Snapshot
        self.assertIn("GEÇTİ", self.studio_panel.lbl_val_badge.text())
        self.assertIn("abcdef0123456789", self.studio_panel.lbl_snapshot.text())
        self.assertIn("master_rev", self.studio_panel.lbl_base_rev.text())
        self.assertIn("task/codex-1", self.studio_panel.lbl_branch.text())
        self.assertEqual(self.studio_panel.checks_table.rowCount(), 2)

        # Verify Changed Files list
        self.assertEqual(self.studio_panel.file_list.count(), 5)  # All Files + 4 files
        self.assertIn("Tüm Değişiklikler", self.studio_panel.file_list.item(0).text())
        self.assertIn("virtuoso/core/scheduler.py", self.studio_panel.file_list.item(1).text())
        self.assertIn("[M]", self.studio_panel.file_list.item(1).text())
        self.assertIn("tests/test_agent.py", self.studio_panel.file_list.item(2).text())
        self.assertIn("[A]", self.studio_panel.file_list.item(2).text())
        self.assertIn("legacy/deprecated.py", self.studio_panel.file_list.item(3).text())
        self.assertIn("[D]", self.studio_panel.file_list.item(3).text())
        self.assertIn("assets/icon.png", self.studio_panel.file_list.item(4).text())
        self.assertIn("İkili", self.studio_panel.file_list.item(4).text())

        # Verify Diff Table in Side-by-Side Mode (default)
        self.assertEqual(self.studio_panel.diff_stack.currentIndex(), 0)  # Side-by-Side
        sbs_table = self.studio_panel.side_by_side_table
        self.assertGreater(sbs_table.rowCount(), 0)
        self.assertEqual(sbs_table.columnCount(), 4)

    def test_switch_to_unified_view(self):
        task_detail = {
            "state": {"id": "t1", "project": "p1", "status": "review_pending"},
            "workspace": {"snapshot_commit": "snap123"},
            "validation": {"status": "passed", "checks": []},
        }
        self.reviews_view.load_task_review(task_detail, SAMPLE_UNIFIED_DIFF)

        # Switch to Unified
        self.studio_panel.btn_mode_unified.click()
        self.assertTrue(self.studio_panel.btn_mode_unified.isChecked())
        self.assertFalse(self.studio_panel.btn_mode_side_by_side.isChecked())
        self.assertEqual(self.studio_panel.diff_stack.currentIndex(), 1)  # Unified

        unified_table = self.studio_panel.unified_table
        self.assertGreater(unified_table.rowCount(), 0)
        self.assertEqual(unified_table.columnCount(), 3)

        # Switch back to Side-by-Side
        self.studio_panel.btn_mode_side_by_side.click()
        self.assertTrue(self.studio_panel.btn_mode_side_by_side.isChecked())
        self.assertEqual(self.studio_panel.diff_stack.currentIndex(), 0)

    def test_file_selection_and_binary_file_card(self):
        task_detail = {
            "state": {"id": "t1", "project": "p1", "status": "review_pending"},
        }
        self.reviews_view.load_task_review(task_detail, SAMPLE_UNIFIED_DIFF)

        # Click specific file: scheduler.py (row 1)
        self.studio_panel.file_list.setCurrentRow(1)
        self.assertEqual(self.studio_panel.selected_file_index, 1)
        self.assertEqual(self.studio_panel.diff_stack.currentIndex(), 0)
        self.assertIn("scheduler.py", self.studio_panel.lbl_current_file.text())

        # Click binary file: icon.png (row 4)
        self.studio_panel.file_list.setCurrentRow(4)
        self.assertEqual(self.studio_panel.selected_file_index, 4)
        self.assertEqual(self.studio_panel.diff_stack.currentIndex(), 2)  # Binary Card
        self.assertIn("icon.png", self.studio_panel.lbl_bin_desc.text())

    def test_file_search_filter(self):
        task_detail = {
            "state": {"id": "t1", "project": "p1", "status": "review_pending"},
        }
        self.reviews_view.load_task_review(task_detail, SAMPLE_UNIFIED_DIFF)

        # Filter for 'test'
        self.studio_panel.txt_filter.setText("test")
        self.assertEqual(len(self.studio_panel.current_filtered_files), 1)
        self.assertEqual(self.studio_panel.current_filtered_files[0].path, "tests/test_agent.py")

        # Clear filter
        self.studio_panel.txt_filter.setText("")
        self.assertEqual(len(self.studio_panel.current_filtered_files), 4)

    def test_empty_diff_and_failed_validation(self):
        task_detail = {
            "state": {"id": "t2", "project": "p1", "status": "failed"},
            "workspace": {"snapshot_commit": "fail_snap"},
            "validation": {
                "status": "failed",
                "checks": [{"name": "lint", "status": "failed", "exit_code": 1}],
            },
        }
        self.reviews_view.load_task_review(task_detail, "")

        self.assertFalse(self.reviews_view.btn_accept.isEnabled())
        self.assertIn("BAŞARISIZ", self.studio_panel.lbl_val_badge.text())
        self.assertEqual(self.studio_panel.diff_stack.currentIndex(), 3)  # Empty Card

    def test_truncated_diff_warning_banner(self):
        task_detail = {
            "state": {"id": "t3", "project": "p1", "status": "review_pending"},
        }
        diff_truncated = SAMPLE_UNIFIED_DIFF + "\n\n[DIFF TRUNCATED]"
        self.reviews_view.load_task_review(task_detail, diff_truncated)

        self.assertFalse(self.studio_panel.banner_truncated.isHidden())

    def test_review_action_signals(self):
        accept_mock = MagicMock()
        rework_mock = MagicMock()
        reject_mock = MagicMock()
        publish_mock = MagicMock()

        self.reviews_view.accept_requested.connect(accept_mock)
        self.reviews_view.rework_requested.connect(rework_mock)
        self.reviews_view.reject_requested.connect(reject_mock)
        self.reviews_view.publish_requested.connect(publish_mock)

        self.reviews_view.set_review_actions_enabled(True, "t_action")

        self.reviews_view.btn_accept.click()
        accept_mock.assert_called_once()
        publish_mock.assert_not_called()  # Rule 7: Accept never triggers publish!

        self.reviews_view.btn_rework.click()
        rework_mock.assert_called_once()

        self.reviews_view.btn_reject.click()
        reject_mock.assert_called_once()

        self.reviews_view.btn_publish.click()
        publish_mock.assert_called_once()


class TestRealCodexTaskReviewStudioIntegration(unittest.TestCase):
    """End-to-end integration test with real git worktree changes created by Codex agent."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="virtuoso_codex_review_")
        # Initialize a real git repo
        subprocess.run(["git", "init"], cwd=self.temp_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "codex@virtuoso.dev"], cwd=self.temp_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Codex Agent"], cwd=self.temp_dir, check=True)

        # Base commit
        base_file = os.path.join(self.temp_dir, "calculator.py")
        with open(base_file, "w") as f:
            f.write("def add(a, b):\n    return a + b\n\ndef subtract(a, b):\n    return a - b\n")

        subprocess.run(["git", "add", "."], cwd=self.temp_dir, check=True)
        subprocess.run(["git", "commit", "-m", "initial commit"], cwd=self.temp_dir, check=True, capture_output=True)

        # Simulate Codex modifying calculator.py and adding test_calculator.py
        with open(base_file, "w") as f:
            f.write("def add(a, b):\n    # Optimized addition\n    return int(a) + int(b)\n\ndef subtract(a, b):\n    return a - b\n\ndef multiply(a, b):\n    return a * b\n")

        test_file = os.path.join(self.temp_dir, "test_calculator.py")
        with open(test_file, "w") as f:
            f.write("from calculator import add, multiply\n\ndef test_math():\n    assert add(2, 3) == 5\n    assert multiply(2, 4) == 8\n")

        # Generate real git diff
        diff_res = subprocess.run(["git", "diff"], cwd=self.temp_dir, check=True, capture_output=True, text=True)
        self.real_patch = diff_res.stdout

        self.pr_panel = PRReviewPanel()
        self.reviews_view = ReviewsView(pr_panel=self.pr_panel)

    def tearDown(self):
        self.reviews_view.deleteLater()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_real_codex_diff_in_review_studio(self):
        self.assertIn("diff --git a/calculator.py b/calculator.py", self.real_patch)
        self.assertIn("Optimized addition", self.real_patch)

        task_detail = {
            "state": {
                "id": "task_codex_calc_42",
                "project": "math_service",
                "status": "review_pending",
                "agent": "codex",
            },
            "workspace": {
                "workspace_id": "ws_codex_calc",
                "snapshot_commit": "c0d3x5nap5h0t",
                "base_revision": "HEAD~1",
                "branch": "task/calc-opt",
            },
            "validation": {
                "status": "passed",
                "checks": [
                    {"name": "pytest", "status": "passed", "exit_code": 0},
                    {"name": "mypy", "status": "passed", "exit_code": 0},
                ],
            },
        }

        self.reviews_view.load_task_review(task_detail, self.real_patch)

        # Verify real diff parsed
        files = self.reviews_view.studio_panel.all_files
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].path, "calculator.py")
        self.assertGreater(files[0].insertions, 0)
        self.assertGreater(files[0].deletions, 0)

        # Verify Side-by-Side Table rendering
        sbs_table = self.reviews_view.studio_panel.side_by_side_table
        self.assertGreater(sbs_table.rowCount(), 0)

        # Find row containing 'Optimized addition'
        found = False
        for r in range(sbs_table.rowCount()):
            item = sbs_table.item(r, 3)
            if item and "Optimized addition" in item.text():
                found = True
                break
        self.assertTrue(found, "Optimized addition line rendered in side-by-side table")

        # Verify buttons & human in the loop safety
        self.assertTrue(self.reviews_view.btn_accept.isEnabled())
        self.assertTrue(self.reviews_view.btn_publish.isEnabled())


if __name__ == "__main__":
    unittest.main()
