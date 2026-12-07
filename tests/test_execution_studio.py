"""Comprehensive unit and integration test suite for Virtuoso Desktop V2 Live Execution Studio."""

import json
import unittest
from pathlib import Path
from typing import Any, Dict, Tuple

import env_guards  # noqa: E402
from qt_cleanup import dispose_widget  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QApplication

from virtuoso.ui.desktop.api_client import DesktopApiClient
from virtuoso.ui.desktop.execution_view import (
    ExecutionStudioView,
    calculate_uptime,
    format_duration,
    resolve_canonical_run,
)
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow


# Ensure QApplication instance exists for offscreen Qt tests
app = QApplication.instance() or QApplication([])


REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_TASK_DIR = REPO_ROOT / "projects" / ".virtuoso" / "projects" / "e2e-desktop-test" / "tasks" / "task_ad83acb453da45b1bd7ebf1b27c2bff9"

CANONICAL_FIXTURE_STATE = {
    "id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
    "project": "e2e-desktop-test",
    "status": "succeeded",
    "agent": "claude-code",
    "requested_agent": "claude-code",
    "selected_agent": "claude-code",
    "attempt": 3,
    "started_at": "2026-11-04T19:33:52.136189+00:00",
    "completed_at": "2026-11-05T07:16:31.384490+00:00",
    "last_error_message": "OpenAI Codex v0.163.0\nmodel: gpt-6.1-sol\nERROR: You’ve hit your usage limit.",
    "last_failure_type": "nonzero_exit",
    "required_capabilities": ["code.generate", "code.modify"],
}

CANONICAL_FIXTURE_RUNS = [
    {
        "run_id": "run_c60674573fa944f8b496ddf13a1a8dac",
        "task_id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
        "attempt": 1,
        "agent": "claude-code",
        "status": "failed",
        "pid": 827920,
        "exit_code": 1,
        "error_type": "quota",
        "started_at": "2026-11-04T19:33:52.314384+00:00",
        "finished_at": "2026-11-04T19:33:59.868657+00:00",
        "heartbeat_at": "2026-11-04T19:33:59.868657+00:00",
    },
    {
        "run_id": "run_a802931792414ae292f102c4c14409e0",
        "task_id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
        "attempt": 2,
        "agent": "codex",
        "status": "failed",
        "pid": 828445,
        "exit_code": 1,
        "error_type": "nonzero_exit",
        "started_at": "2026-11-04T19:34:00.102272+00:00",
        "finished_at": "2026-11-04T19:34:04.202009+00:00",
        "heartbeat_at": "2026-11-04T19:34:04.210186+00:00",
    },
    {
        "run_id": "run_383f4b67545a42a79a0893350dba5474",
        "task_id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
        "attempt": 3,
        "agent": "claude-code",
        "status": "succeeded",
        "pid": 164731,
        "exit_code": 0,
        "error_type": None,
        "started_at": "2026-11-05T07:16:14.711759+00:00",
        "finished_at": "2026-11-05T07:16:31.326773+00:00",
        "heartbeat_at": "2026-11-05T07:16:31.384490+00:00",
    },
]

CANONICAL_FIXTURE_ATTEMPTS = [
    {
        "attempt": 1,
        "agent": "claude-code",
        "stdout": "You've hit your session limit · resets 12:10am (Europe/Istanbul)\n",
        "stderr": "",
        "exit_code": 1,
        "error_type": "quota",
        "success": False,
        "started_at": "2026-11-04T19:33:52.314384+00:00",
        "finished_at": "2026-11-04T19:33:59.868657+00:00",
        "duration_seconds": 7.55,
    },
    {
        "attempt": 2,
        "agent": "codex",
        "stdout": "",
        "stderr": (
            "OpenAI Codex v0.163.0\n"
            "--------\n"
            "workdir: /home/vest/virtuoso/projects/.virtuoso/worktrees/e2e-desktop-test/task_ad83acb453da45b1bd7ebf1b27c2bff9/attempt-1-ddf67ab6\n"
            "model: gpt-6.1-sol\n"
            "provider: openai\n"
            "--------\n"
            "ERROR: You’ve hit your usage limit. Upgrade to Pro\n"
        ),
        "exit_code": 1,
        "error_type": "nonzero_exit",
        "success": False,
        "started_at": "2026-11-04T19:34:00.383995+00:00",
        "finished_at": "2026-11-04T19:34:04.202009+00:00",
        "duration_seconds": 3.82,
    },
    {
        "attempt": 3,
        "agent": "claude-code",
        "stdout": "I added `math_utils.py` with `factorial(n: int) -> int`. All 4 tests pass.\n",
        "stderr": "",
        "exit_code": 0,
        "error_type": None,
        "success": True,
        "started_at": "2026-11-05T07:16:14.711759+00:00",
        "finished_at": "2026-11-05T07:16:31.326773+00:00",
        "duration_seconds": 16.6,
    },
]

CANONICAL_FIXTURE_VALIDATIONS = [
    {
        "validation_id": "validation_ed3ce53fde934ad7871810a598b21544",
        "attempt": 3,
        "status": "passed",
        "checks": [{"name": "unittest", "status": "passed", "exit_code": 0}],
        "summary": "4/4 tests passed",
    }
]

CANONICAL_FIXTURE_REVIEWS = [
    {
        "review_id": "review_88c0728d00eb40f8a2908d62103fc9f3",
        "status": "accepted",
        "reviewer": "operator",
        "decision": "accept",
    }
]

CANONICAL_FIXTURE_ROUTINGS = [
    {"routing_id": "routing_4b150a63e1494a0e9ec227e7551e1b99", "attempt": 1, "selected_agent": "claude-code"},
    {"routing_id": "routing_codex_fb", "attempt": 2, "selected_agent": "codex"},
    {"routing_id": "routing_c5a09d484b0b47be854faef8705ddd31", "attempt": 3, "selected_agent": "claude-code"},
]


def load_real_task_fixture() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Load real Codex task records from repository or deterministic canonical fixture."""
    state_file = REAL_TASK_DIR / "state.json"
    if state_file.exists():
        state_data = json.loads(state_file.read_text(encoding="utf-8"))
        attempts_data = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((REAL_TASK_DIR / "attempts").glob("attempt_*.json"))]
        runs_data = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((REAL_TASK_DIR / "runs").glob("run_*.json"))]
        validations_data = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((REAL_TASK_DIR / "validations").glob("validation_*.json"))]
        reviews_data = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((REAL_TASK_DIR / "reviews").glob("review_*.json"))]
        routings_data = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((REAL_TASK_DIR / "routing").glob("routing_*.json"))]
    else:
        state_data = json.loads(json.dumps(CANONICAL_FIXTURE_STATE))
        attempts_data = json.loads(json.dumps(CANONICAL_FIXTURE_ATTEMPTS))
        runs_data = json.loads(json.dumps(CANONICAL_FIXTURE_RUNS))
        validations_data = json.loads(json.dumps(CANONICAL_FIXTURE_VALIDATIONS))
        reviews_data = json.loads(json.dumps(CANONICAL_FIXTURE_REVIEWS))
        routings_data = json.loads(json.dumps(CANONICAL_FIXTURE_ROUTINGS))

    # Guarantee canonical state.id is always present
    if not state_data.get("id"):
        state_data["id"] = "task_ad83acb453da45b1bd7ebf1b27c2bff9"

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
        detail, logs = load_real_task_fixture()
        task_id = detail["state"]["id"]
        project = "e2e-desktop-test"

        self.studio.load_task(detail, logs, project, task_id)

        # 1. Verify Active Agent & Model in Details Panel
        # In real task, attempt 3 is active/latest with claude-code; its record
        # names no model, so the panel shows "-" rather than a guess (#221).
        panel = self.studio.details_panel
        self.assertIn("Attempt 3", panel.lbl_attempt.text())
        self.assertEqual(panel.lbl_agent.text(), "claude-code")
        self.assertEqual(panel.lbl_model.text(), "-")

        # In Attempt 2, Codex ran with gpt-6.1-sol (verified via canonical run isolation)
        canon_2 = resolve_canonical_run(detail, logs, target_attempt=2)
        self.assertEqual(canon_2["agent"], "codex")
        self.assertEqual(canon_2["model"], "gpt-6.1-sol")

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

    def test_run_error_secret_split_at_bound_is_not_leaked(self) -> None:
        """#72: the run error label is bounded to 500 characters after redaction."""
        token = "Zq7Xw9LmPk2Rt"  # fake
        message = "e" * (500 - len(" Bearer ") - 7) + " Bearer " + token
        detail = {"state": {"id": "task_err", "status": "failed", "attempt": 1, "agent": "codex"}}
        logs = {"attempts": [{"attempt": 1, "agent": "codex", "exit_code": 1,
                              "error_type": "Boom", "error_message": message}]}

        self.studio.details_panel.update_run_details(detail, logs, "p1", "task_err")

        shown = self.studio.details_panel.lbl_error_msg.text()
        self.assertTrue(shown)
        self.assertNotIn(token[:7], shown)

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

    def test_list_refresh_and_programmatic_select_do_not_emit_selection(self) -> None:
        """#92: only an operator's click selects a session; rebuilds and syncs stay silent.

        A refresh that re-selected the previous row used to emit
        ``session_selected``; the main window answered with a detail load and a
        sessions fetch, whose result refreshed the list again: an endless
        fetch loop.
        """
        slist = self.studio.sessions_list
        tasks = [
            {"state": {"id": "task_1", "project": "proj_a", "agent": "codex", "status": "running"}},
            {"state": {"id": "task_2", "project": "proj_a", "agent": "codex", "status": "failed"}},
        ]
        emitted = []
        slist.session_selected.connect(lambda project, task_id: emitted.append(task_id))
        slist.update_sessions(tasks=tasks, projects=["proj_a"])
        emitted.clear()  # the first-row default may announce itself once

        slist.list_widget.setCurrentRow(1)  # operator click
        self.assertEqual(emitted, ["task_2"])

        slist.update_sessions(tasks=tasks, projects=["proj_a"])  # refresh keeps the selection
        slist.select_task("task_1")  # main window syncs another view's choice
        self.assertEqual(emitted, ["task_2"])
        self.assertEqual(slist.list_widget.currentItem().data(Qt.UserRole)["task_id"], "task_1")

    def test_main_window_integration_and_navigation(self) -> None:
        """Verify Execution Studio integration in MainWindow sidebar, tabs, and jump-to-review."""
        client = DesktopApiClient()
        win = VirtuosoMainWindow(api_client=client, refresh_interval_ms=0, auto_fetch=False)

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
            dispose_widget(win)

    def test_uptime_calculation(self) -> None:
        """Verify uptime formatting and active state calculation."""
        self.assertEqual(format_duration(45.2), "45.2s")
        self.assertEqual(format_duration(125), "2m 5s")
        self.assertEqual(format_duration(3665), "1h 1m")

        # Finished run
        up, is_act = calculate_uptime("2026-11-04T10:00:00Z", "2026-11-04T10:02:30Z")
        self.assertEqual(up, "2m 30s")
        self.assertFalse(is_act)


    def test_left_session_list_not_empty_on_direct_load_task(self) -> None:
        """Verify left sessions list is automatically populated when load_task is called directly."""
        detail, logs = load_real_task_fixture()
        task_id = detail["state"]["id"]

        # Ensure studio starts with empty list
        self.assertEqual(self.studio.sessions_list.list_widget.count(), 0)

        # Call load_task directly
        self.studio.load_task(detail, logs, "e2e-desktop-test", task_id)

        # Sessions list must NOT be empty
        self.assertGreaterEqual(self.studio.sessions_list.list_widget.count(), 1)
        selected_items = self.studio.sessions_list.list_widget.selectedItems()
        self.assertEqual(len(selected_items), 1)
        data = selected_items[0].data(Qt.UserRole)
        self.assertEqual(data["task_id"], task_id)

    def test_canonical_run_telemetry_isolation(self) -> None:
        """Requirement #4: Verify model, agent, and attempt come strictly from the canonical run record.

        Attempt 3 (claude-code) must NEVER inherit model: gpt-6.1-sol from Attempt 2's stderr.
        """
        detail, logs = load_real_task_fixture()

        # Resolve for Attempt 3 (latest/succeeded run)
        canon_3 = resolve_canonical_run(detail, logs, target_attempt=3)
        self.assertEqual(canon_3["attempt"], 3)
        self.assertEqual(canon_3["agent"], "claude-code")
        # No model in attempt 3's own record: unknown, never a per-agent guess (#221)
        self.assertEqual(canon_3["model"], "-")
        self.assertNotEqual(canon_3["model"], "gpt-6.1-sol")
        self.assertEqual(canon_3["exit_code"], "0")

        # Resolve for Attempt 2 (codex run with error and stderr model)
        canon_2 = resolve_canonical_run(detail, logs, target_attempt=2)
        self.assertEqual(canon_2["attempt"], 2)
        self.assertEqual(canon_2["agent"], "codex")
        self.assertEqual(canon_2["model"], "gpt-6.1-sol")
        self.assertEqual(canon_2["error_type"], "nonzero_exit")
        self.assertEqual(canon_2["exit_code"], "1")

        # Test panel display for Attempt 3
        self.studio.details_panel.update_run_details(detail, logs, "e2e-desktop-test", detail["state"]["id"])
        self.assertEqual(self.studio.details_panel.lbl_agent.text(), "claude-code")
        self.assertEqual(self.studio.details_panel.lbl_model.text(), "-")
        self.assertNotEqual(self.studio.details_panel.lbl_model.text(), "gpt-6.1-sol")
        self.assertEqual(self.studio.details_panel.lbl_attempt.text(), "Attempt 3")

    def test_responsive_readability_at_resolutions(self) -> None:
        """Requirement #2: Verify Right Panel readability at 1200x750 and 1440x900 without squashing."""
        detail, logs = load_real_task_fixture()
        self.studio.load_task(detail, logs, "e2e-desktop-test", detail["state"]["id"])

        # Test 1200x750 screen allocation (central studio splitter width ~1020px)
        self.studio.resize(1020, 680)
        self.studio.splitter.resize(1020, 680)
        self.studio.resizeEvent(QResizeEvent(QSize(1020, 680), QSize(0, 0)))

        sizes_1200 = self.studio.splitter.sizes()
        # Right panel must have at least 260px allocated
        self.assertGreaterEqual(sizes_1200[2], 260)
        self.assertGreaterEqual(sizes_1200[0], 180)

        # Verify compact labels are present and readable
        panel = self.studio.details_panel
        self.assertTrue(panel.lbl_agent.text())
        self.assertTrue(panel.lbl_model.text())
        self.assertTrue(panel.lbl_provider.text())
        self.assertTrue(panel.lbl_pid.text())
        self.assertTrue(panel.lbl_heartbeat.text())
        self.assertTrue(panel.lbl_uptime.text())

        # Test 1440x900 screen allocation (central studio splitter width ~1240px)
        self.studio.resize(1240, 800)
        self.studio.splitter.resize(1240, 800)
        self.studio.resizeEvent(QResizeEvent(QSize(1240, 800), QSize(1020, 680)))

        sizes_1440 = self.studio.splitter.sizes()
        self.assertGreaterEqual(sizes_1440[2], 290)

    def test_connection_status_update_on_fetch_success(self) -> None:
        """Requirement #3: Verify connection status does NOT get stuck on 'Başlatılıyor...'."""
        from unittest.mock import MagicMock
        client = MagicMock(spec=DesktopApiClient)
        client.is_uds = True
        client.socket_path = "/tmp/virtuoso_test.sock"
        client.base_url = "http://127.0.0.1:8000"

        win = VirtuosoMainWindow(api_client=client, refresh_interval_ms=0, auto_fetch=False)
        try:
            # Initially shows '● Başlatılıyor...'
            self.assertIn("Başlatılıyor", win.status_indicator.text())

            # Simulate successful fetch response even if selected_project was None initially
            mock_result = (
                {"status": "ok", "principal": "tester"},
                ["proj1"],
                [],
                {},
                None,
                None,
                {},
                0,
                "proj1",
                None,
                None,
                None,
                None,
            )
            win._handle_fetch_success(mock_result, silent=True)

            # Must immediately switch to '● Connected'
            self.assertIn("Connected", win.status_indicator.text())
            self.assertNotIn("Başlatılıyor", win.status_indicator.text())
            self.assertIn("tester", win.lbl_principal.text())
        finally:
            dispose_widget(win)


if __name__ == "__main__":
    unittest.main()
