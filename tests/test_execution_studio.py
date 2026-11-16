"""Comprehensive unit and integration test suite for Virtuoso Desktop V2 Live Execution Studio."""

import json
import os
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from virtuoso.ui.desktop.api_client import DesktopApiClient
from virtuoso.ui.desktop.execution_view import (
    ExecutionEvent,
    ExecutionRunDetailsPanel,
    ExecutionSessionsList,
    ExecutionStudioView,
    ExecutionTerminalStudio,
    calculate_uptime,
    format_duration,
)
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow


# Ensure QApplication instance exists for offscreen Qt tests
app = QApplication.instance() or QApplication([])


REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_TASK_DIR = REPO_ROOT / "projects" / ".virtuoso" / "projects" / "e2e-desktop-test" / "tasks" / "task_ad83acb453da45b1bd7ebf1b27c2bff9"


def load_real_task_fixture() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Load real Codex task records from repository."""
    state_file = REAL_TASK_DIR / "state.json"
    state_data = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}

    attempts_data = []
    for att_file in sorted((REAL_TASK_DIR / "attempts").glob("attempt_*.json")):
        attempts_data.append(json.loads(att_file.read_text(encoding="utf-8")))

    runs_data = []
    for run_file in sorted((REAL_TASK_DIR / "runs").glob("run_*.json")):
        runs_data.append(json.loads(run_file.read_text(encoding="utf-8")))

    validations_data = []
    for val_file in sorted((REAL_TASK_DIR / "validations").glob("validation_*.json")):
        validations_data.append(json.loads(val_file.read_text(encoding="utf-8")))

    reviews_data = []
    for rev_file in sorted((REAL_TASK_DIR / "reviews").glob("review_*.json")):
        reviews_data.append(json.loads(rev_file.read_text(encoding="utf-8")))

    routings_data = []
    for rout_file in sorted((REAL_TASK_DIR / "routing").glob("routing_*.json")):
        routings_data.append(json.loads(rout_file.read_text(encoding="utf-8")))

    detail = {
        "state": state_data,
        "runs": runs_data,
        "active_pid": None,
        "last_heartbeat": runs_data[-1].get("heartbeat_at") if runs_data else None,
        "validations": validations_data,
        "reviews": reviews_data,
        "routings": routings_data,
    }

    # Synthesize logs format
    log_content_lines = []
    for att in attempts_data:
        log_content_lines.append(f"=== Attempt {att.get('attempt')} | Agent: {att.get('agent')} ===")
        if att.get("stdout"):
            log_content_lines.append(att["stdout"])
        if att.get("stderr"):
            log_content_lines.append("STDERR:")
            log_content_lines.append(att["stderr"])

    logs = {
        "task_id": state_data.get("id", "task_ad83acb453da45b1bd7ebf1b27c2bff9"),
        "project": "e2e-desktop-test",
        "total_lines": len(log_content_lines),
        "returned_lines": len(log_content_lines),
        "content": "\n".join(log_content_lines),
        "attempts": attempts_data,
    }

    return detail, logs


Tuple_Data = tuple[Dict[str, Any], Dict[str, Any]]


class TestExecutionStudio(unittest.TestCase):
    """Test suite for Live Execution Studio components and integration."""

    def setUp(self) -> None:
        self.studio = ExecutionStudioView()

    def tearDown(self) -> None:
        self.studio.deleteLater()

    def test_three_column_layout_structure(self) -> None:
        """Verify the 3-column splitter structure: sessions list, terminal, and run details."""
        self.assertIsNotNone(self.studio.sessions_list)
        self.assertIsNotNone(self.studio.terminal_studio)
        self.assertIsNotNone(self.studio.details_panel)

        # Check splitter children count
        self.assertEqual(self.studio.splitter.count(), 3)
        self.assertEqual(self.studio.splitter.widget(0), self.studio.sessions_list)
        self.assertEqual(self.studio.splitter.widget(1), self.studio.terminal_studio)
        self.assertEqual(self.studio.splitter.widget(2), self.studio.details_panel)

    def test_real_codex_records_loading_and_telemetry(self) -> None:
        """Verify loading real Codex records from e2e-desktop-test repository data."""
        if not REAL_TASK_DIR.exists():
            self.skipTest("Real task directory not found")

        detail, logs = load_real_task_fixture()
        task_id = detail["state"]["id"]
        project = "e2e-desktop-test"

        self.studio.load_task(detail, logs, project, task_id)

        # 1. Verify Active Agent & Model in Details Panel
        # In real task, attempt 2 was Codex with gpt-6.1-sol
        panel = self.studio.details_panel
        self.assertIn("Attempt 3", panel.lbl_attempt.text())

        # Model detection from Codex stderr: 'gpt-6.1-sol'
        self.assertEqual(panel.lbl_model.text(), "gpt-6.1-sol")

        # PID loaded from run records
        self.assertIn("PID:", panel.lbl_pid.text())
        self.assertTrue("827987" in panel.lbl_pid.text() or "164731" in panel.lbl_pid.text())

        # Heartbeat loaded
        self.assertIn("2026-11", panel.lbl_heartbeat.text())

        # Terminal header updated
        term = self.studio.terminal_studio
        self.assertIn(task_id, term.lbl_active_header.text())

    def test_stream_switching_stdout_stderr_combined(self) -> None:
        """Verify switching between Combined, STDOUT, and STDERR streams."""
        term = self.studio.terminal_studio

        logs = {
            "content": "COMBINED_STREAM_LINE_1\nCOMBINED_STREAM_LINE_2",
            "attempts": [
                {
                    "attempt": 1,
                    "agent": "codex",
                    "stdout": "STDOUT_SAMPLE_DATA_123",
                    "stderr": "STDERR_SAMPLE_DATA_456",
                }
            ],
        }
        detail = {"state": {"id": "task_stream_test", "status": "running", "attempt": 1, "agent": "codex"}}

        term.load_task_data(detail, logs, "proj_test", "task_stream_test")

        # Default is combined (mode 0)
        self.assertIn("COMBINED_STREAM_LINE", term.terminal_text.toPlainText())

        # Switch to STDOUT (mode 1)
        term._set_stream_mode(1)
        self.assertIn("STDOUT_SAMPLE_DATA_123", term.terminal_text.toPlainText())
        self.assertNotIn("STDERR_SAMPLE_DATA_456", term.terminal_text.toPlainText())

        # Switch to STDERR (mode 2)
        term._set_stream_mode(2)
        self.assertIn("STDERR_SAMPLE_DATA_456", term.terminal_text.toPlainText())
        self.assertNotIn("STDOUT_SAMPLE_DATA_123", term.terminal_text.toPlainText())

        # Switch back to Combined (mode 0)
        term._set_stream_mode(0)
        self.assertIn("COMBINED_STREAM_LINE", term.terminal_text.toPlainText())

    def test_quota_error_and_fallback_events_timeline(self) -> None:
        """Requirement #6: Verify quota errors and fallback triggers appear as prominent events."""
        detail, logs = load_real_task_fixture() if REAL_TASK_DIR.exists() else ({}, {})
        if not detail:
            # Synthetic fallback scenario
            detail = {
                "state": {"id": "task_fb", "agent": "codex", "status": "running", "attempt": 2},
                "routings": [{"attempt": 1, "selected_agent": "claude-code"}, {"attempt": 2, "selected_agent": "codex"}],
            }
            logs = {
                "attempts": [
                    {
                        "attempt": 1,
                        "agent": "claude-code",
                        "error_type": "quota",
                        "stdout": "You've hit your session limit · resets 12:10am",
                        "started_at": "2026-11-04T19:33:52Z",
                        "finished_at": "2026-11-04T19:33:59Z",
                        "exit_code": 1,
                    },
                    {
                        "attempt": 2,
                        "agent": "codex",
                        "stderr": "OpenAI Codex: model: gpt-6.1-sol\nERROR: You’ve hit your usage limit.",
                        "started_at": "2026-11-04T19:34:00Z",
                        "finished_at": "2026-11-04T19:34:04Z",
                        "exit_code": 1,
                    },
                ]
            }

        term = self.studio.terminal_studio
        term.load_task_data(detail, logs, "e2e-desktop-test", "task_test")

        events = term._synthesize_events()

        # Check for Quota Error Event
        quota_events = [ev for ev in events if ev.event_type == "quota_error"]
        self.assertTrue(len(quota_events) >= 1, "At least one quota error event must be synthesized")
        first_quota = quota_events[0]
        self.assertIn("KOTA", first_quota.title.upper())
        self.assertTrue(first_quota.is_alert)

        # Check for Fallback Event
        fallback_events = [ev for ev in events if ev.event_type == "fallback"]
        self.assertTrue(len(fallback_events) >= 1, "Fallback trigger event must be synthesized")
        fb = fallback_events[0]
        self.assertIn("FALLBACK", fb.title.upper())
        self.assertIn("codex", fb.detail.lower())
        self.assertTrue(fb.is_fallback)

        # Check Banner in Details Panel
        self.studio.details_panel.update_run_details(detail, logs, "e2e-desktop-test", "task_test")
        self.assertFalse(self.studio.details_panel.banner_quota_fallback.isHidden())
        self.assertIn("fallback", self.studio.details_panel.banner_quota_fallback.text().lower())

    def test_log_search_and_filtering(self) -> None:
        """Requirement #5: Verify log search filters lines dynamically and displays match count."""
        term = self.studio.terminal_studio
        sample_log = "\n".join([f"line {i}: payload_{'ALPHA' if i % 2 == 0 else 'BETA'}" for i in range(100)])
        term.raw_combined = sample_log
        term.active_stream_tab = 0

        # Initial: all 100 lines
        term._filter_terminal_output()
        self.assertEqual(len(term.terminal_text.toPlainText().splitlines()), 100)

        # Search for ALPHA: exactly 50 lines
        term.search_filter_input.setText("ALPHA")
        self.assertEqual(len(term.terminal_text.toPlainText().splitlines()), 50)
        self.assertIn("50/100", term.lbl_match_count.text())

        # Clear search: returns to 100 lines
        term.search_filter_input.clear()
        self.assertEqual(len(term.terminal_text.toPlainText().splitlines()), 100)
        self.assertEqual(term.lbl_match_count.text(), "")

    def test_performance_protection_line_cap(self) -> None:
        """Requirement #5: Verify performance protection bounds huge outputs without crashing."""
        term = self.studio.terminal_studio
        # Create 8,000 lines (exceeds MAX_BUFFER_LINES = 5,000)
        huge_log = "\n".join([f"log_entry_line_number_{i:05d}" for i in range(8000)])
        term.raw_combined = huge_log
        term.active_stream_tab = 0

        term._filter_terminal_output()

        rendered_lines = term.terminal_text.toPlainText().splitlines()
        self.assertLessEqual(len(rendered_lines), term.MAX_BUFFER_LINES)
        self.assertFalse(term.lbl_perf_guard.isHidden())
        self.assertIn("Performans Koruması", term.lbl_perf_guard.text())

    def test_secret_redaction_hygiene(self) -> None:
        """Security: Verify API keys, tokens, and authorization headers are strictly redacted."""
        term = self.studio.terminal_studio
        sensitive_log = (
            "Starting agent session...\n"
            "ANTHROPIC_API_KEY=sk-ant-api03-abcdef1234567890abcdef\n"
            "Authorization: Bearer secret_bearer_token_xyz987654\n"
            "GITHUB_TOKEN: ghp_1234567890abcdef1234567890abcdef1234\n"
            "Safe configuration parameter: timeout=900\n"
        )
        logs = {"content": sensitive_log, "attempts": []}
        detail = {"state": {"id": "task_sec", "status": "running"}}

        term.load_task_data(detail, logs, "sec_proj", "task_sec")

        rendered = term.terminal_text.toPlainText()
        self.assertNotIn("sk-ant-api03-abcdef1234567890abcdef", rendered)
        self.assertNotIn("secret_bearer_token_xyz987654", rendered)
        self.assertNotIn("ghp_1234567890abcdef1234567890abcdef1234", rendered)
        self.assertIn("[REDACTED]", rendered)
        self.assertIn("timeout=900", rendered)

    def test_transition_to_review_studio_signal(self) -> None:
        """Requirement #7: Verify transition to Review Studio when task finishes or is review_pending."""
        panel = self.studio.details_panel

        detail = {
            "state": {"id": "task_done_review", "status": "review_pending", "attempt": 1, "agent": "codex"},
            "reviews": [{"review_id": "rev_1", "status": "pending"}],
        }
        logs = {"attempts": []}

        panel.update_run_details(detail, logs, "p1", "task_done_review")

        # Button must be enabled
        self.assertTrue(panel.btn_jump_to_review.isEnabled())
        self.assertIn("Review Studio", panel.btn_jump_to_review.text())

        # Test signal emission
        emitted_task_ids = []
        self.studio.navigate_to_review.connect(lambda tid: emitted_task_ids.append(tid))

        panel.btn_jump_to_review.click()
        self.assertEqual(emitted_task_ids, ["task_done_review"])

    def test_sessions_list_filtering(self) -> None:
        """Verify left column sessions list filtering by project, agent, and query."""
        slist = self.studio.sessions_list
        tasks = [
            {"state": {"id": "task_1", "project": "proj_a", "agent": "codex", "status": "running"}},
            {"state": {"id": "task_2", "project": "proj_b", "agent": "claude-code", "status": "succeeded"}},
            {"state": {"id": "task_3", "project": "proj_a", "agent": "antigravity", "status": "failed"}},
        ]
        slist.update_sessions(tasks=tasks, projects=["proj_a", "proj_b"])

        self.assertEqual(slist.list_widget.count(), 3)

        # Filter by agent 'codex'
        slist.combo_agent.setCurrentText("codex")
        self.assertEqual(slist.list_widget.count(), 1)

        # Reset agent filter
        slist.combo_agent.setCurrentText("Tüm Ajanlar")
        self.assertEqual(slist.list_widget.count(), 3)

        # Search query 'proj_b'
        slist.search_input.setText("proj_b")
        self.assertEqual(slist.list_widget.count(), 1)

    def test_main_window_integration_and_navigation(self) -> None:
        """Verify Execution Studio integration in MainWindow sidebar, tabs, and jump-to-review."""
        client = DesktopApiClient()
        win = VirtuosoMainWindow(api_client=client, auto_fetch=False)

        try:
            # Check presence of execution view and sidebar button
            self.assertIsNotNone(win.execution_view)
            self.assertIsNotNone(win.btn_side_execution)

            # Switch to execution view
            win._set_active_view("execution")
            self.assertTrue(win.btn_side_execution.isChecked())
            self.assertEqual(win.center_tabs.currentIndex(), 4)
            self.assertFalse(win.left_widget.isVisible())
            self.assertFalse(win.right_scroll.isVisible())

            # Test transition to review studio helper
            win._jump_to_review_studio("task_test_123")
            self.assertTrue(win.btn_side_reviews.isChecked())
            self.assertEqual(win.center_tabs.currentIndex(), 3)
        finally:
            win.close()
            win.deleteLater()

    def test_uptime_calculation(self) -> None:
        """Verify uptime formatting and active state calculation."""
        self.assertEqual(format_duration(45.2), "45.2s")
        self.assertEqual(format_duration(125), "2m 5s")
        self.assertEqual(format_duration(3665), "1h 1m")

        # Finished run
        up, is_act = calculate_uptime("2026-11-04T10:00:00Z", "2026-11-04T10:02:30Z")
        self.assertEqual(up, "2m 30s")
        self.assertFalse(is_act)


if __name__ == "__main__":
    unittest.main()
