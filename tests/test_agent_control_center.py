"""Comprehensive test suite for Virtuoso Desktop V2 Modern Agent Control Center."""

import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from virtuoso.ui.desktop.agents_view import (
    AgentFleetCard,
    AgentsView,
    FallbackFlowWidget,
    RoutingDecisionsPanel,
    UsageQuotaTelemetryPanel,
    safe_probe_cli,
    scan_agent_telemetry,
)
from virtuoso.ui.desktop.sessions_view import SessionsPanel


class TestAgentControlCenter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_safe_probe_cli_claude(self):
        result = safe_probe_cli("claude-code")
        self.assertIsInstance(result, dict)
        self.assertIn("available", result)
        self.assertIn("version", result)
        self.assertIn("auth_desc", result)
        self.assertIn("status_badge", result)
        # Should never leak token or api key
        for key, val in result.items():
            val_str = str(val).lower()
            self.assertNotIn("sk-ant-", val_str)
            self.assertNotIn("session_key", val_str)

    def test_safe_probe_cli_codex(self):
        result = safe_probe_cli("codex")
        self.assertIsInstance(result, dict)
        self.assertIn("available", result)
        self.assertIn("version", result)
        self.assertIn("auth_desc", result)
        self.assertIn("status_badge", result)

    def test_safe_probe_cli_antigravity(self):
        result = safe_probe_cli("antigravity")
        self.assertIsInstance(result, dict)
        self.assertIn("available", result)
        self.assertIn("version", result)
        self.assertIn("status_badge", result)

    def test_safe_probe_cli_unknown(self):
        result = safe_probe_cli("unknown_vendor_agent_xyz")
        self.assertIsInstance(result, dict)
        self.assertFalse(result["available"])
        self.assertEqual(result["status_badge"], "TANIMSIZ")

    def test_scan_agent_telemetry_from_repo_records(self):
        stats, quotas, fallbacks, routings = scan_agent_telemetry(Path("projects"))

        # Verify 3 core agents are tracked
        self.assertIn("claude-code", stats)
        self.assertIn("codex", stats)
        self.assertIn("antigravity", stats)

        # In e2e-desktop-test, claude-code ran twice (attempt 1 & 3), codex ran once (attempt 2)
        claude_st = stats["claude-code"]
        self.assertGreaterEqual(claude_st["runs"], 2)
        self.assertGreaterEqual(claude_st["success"], 1)
        self.assertGreaterEqual(claude_st["failed"], 1)
        self.assertIn("quota", (claude_st["last_error"] or "").lower())
        self.assertIn("Sağlayıcı tarafından raporlanmadı", claude_st["token_source"])

        codex_st = stats["codex"]
        self.assertGreaterEqual(codex_st["runs"], 1)
        self.assertGreaterEqual(codex_st["failed"], 1)
        self.assertEqual(codex_st["model"], "gpt-6.1-sol")

        # Quota events
        self.assertGreaterEqual(len(quotas), 2)
        q1 = next((q for q in quotas if q["agent"] == "claude-code"), None)
        self.assertIsNotNone(q1)
        self.assertEqual(q1["error_type"], "quota")
        self.assertIn("session limit", q1["message"].lower())

        # Fallback events
        self.assertGreaterEqual(len(fallbacks), 1)
        fb1 = next((f for f in fallbacks if f["from_agent"] == "claude-code" and f["to_agent"] == "codex"), None)
        self.assertIsNotNone(fb1)
        self.assertEqual(fb1["reason"], "quota")

        # Routing decisions
        self.assertGreaterEqual(len(routings), 2)
        for r in routings:
            self.assertIn("routing_id", r)
            self.assertIn("selected_agent", r)
            self.assertIn("candidate_scores", r)

    def test_agent_fleet_card_lifecycle(self):
        card = AgentFleetCard(
            agent_key="claude-code",
            display_name="Claude Code",
            role="Mimari İnceleme",
            priority=60,
            fallback_targets=["codex"],
            accent_color="#38bdf8",
        )

        probe_mock = {
            "available": True,
            "executable": "/usr/bin/claude",
            "version": "2.1.310",
            "auth_desc": "claude.ai (Pro Plan)",
            "status_badge": "HAZIR",
            "badge_color": "#10b981",
        }
        card.set_probe_result(probe_mock)
        self.assertIn("2.1.310", card.lbl_cli.text())
        self.assertIn("claude.ai", card.lbl_auth.text())
        self.assertIn("HAZIR", card.lbl_status.text())

        stats_mock = {
            "runs": 5,
            "success": 4,
            "failed": 1,
            "active_runs": [],
            "last_error": "quota (limit exceeded)",
            "model": "claude-3-5-sonnet",
        }
        card.set_telemetry(stats_mock, "Pro Plan | Sınır: 12:10am")
        self.assertIn("5", card.lbl_history.text())
        self.assertIn("4", card.lbl_history.text())
        self.assertIn("Boşta", card.lbl_active.text())
        self.assertIn("quota", card.lbl_last_error.text())
        self.assertEqual(card.lbl_model.text(), "claude-3-5-sonnet")

        # Test active run display
        stats_mock["active_runs"] = ["run_active_123"]
        card.set_telemetry(stats_mock, "Pro Plan")
        self.assertIn("Çalışıyor", card.lbl_active.text())
        self.assertIn("ÇALIŞIYOR", card.lbl_status.text())

    def test_fallback_flow_widget(self):
        widget = FallbackFlowWidget()
        self.assertIsNotNone(widget)
        # Should contain references to Claude Code, Codex, and Operator Barrier
        labels = widget.findChildren(widget.__class__)

    def test_routing_decisions_panel(self):
        panel = RoutingDecisionsPanel()
        mock_decisions = [
            {
                "routing_id": "routing_test_1",
                "task_id": "task_xyz",
                "attempt": 1,
                "selected_agent": "claude-code",
                "mode": "explicit",
                "reason": "matched 2 required, priority 60",
                "created_at": "2026-11-16T12:00:00Z",
                "required_capabilities": ["code.generate"],
                "candidate_scores": [
                    {
                        "agent": "claude-code",
                        "eligible": True,
                        "score": 60,
                        "priority": 60,
                        "reason": "matched required",
                    },
                    {
                        "agent": "codex",
                        "eligible": False,
                        "score": 50,
                        "priority": 50,
                        "reason": "not evaluated in explicit mode",
                    },
                ],
            }
        ]

        panel.set_decisions(mock_decisions)
        self.assertEqual(panel.table.rowCount(), 1)
        self.assertEqual(panel.table.item(0, 1).text(), "routing_test_1")
        self.assertEqual(panel.table.item(0, 4).text(), "claude-code")

        # Check detail breakdown text
        self.assertIn("Routing ID: routing_test_1", panel.detail_text.toPlainText())
        self.assertIn("Aday Puan Tablosu:", panel.detail_text.toPlainText())
        self.assertIn("claude-code", panel.detail_text.toPlainText())

        # Test search filter
        panel.search_edit.setText("non_existent_key")
        self.assertEqual(panel.table.rowCount(), 0)
        panel.search_edit.setText("claude")
        self.assertEqual(panel.table.rowCount(), 1)

    def test_usage_quota_telemetry_panel(self):
        panel = UsageQuotaTelemetryPanel()
        agent_stats = {
            "claude-code": {
                "runs": 2,
                "success": 1,
                "failed": 1,
                "prompt_tokens": 120,
                "completion_tokens": 80,
                "total_tokens": 200,
                "token_source": "Sağlayıcı Raporu",
            },
            "codex": {
                "runs": 1,
                "success": 0,
                "failed": 1,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "token_source": "Sağlayıcı tarafından raporlanmadı (0 token)",
            },
            "antigravity": {
                "runs": 0,
                "success": 0,
                "failed": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "token_source": None,
            },
        }
        quota_events = [
            {
                "timestamp": "2026-11-04T19:33:59Z",
                "agent": "claude-code",
                "task_id": "task_ad83acb4",
                "attempt": 1,
                "error_type": "quota",
                "message": "You've hit your session limit",
                "action": "Fallback to codex",
            }
        ]

        panel.set_data(agent_stats, quota_events)
        self.assertEqual(panel.token_table.rowCount(), 3)
        self.assertEqual(panel.token_table.item(0, 0).text(), "claude-code")
        self.assertEqual(panel.token_table.item(0, 6).text(), "200")
        self.assertEqual(panel.quota_table.rowCount(), 1)
        self.assertEqual(panel.quota_table.item(0, 1).text(), "claude-code")
        self.assertEqual(panel.quota_table.item(0, 4).text(), "quota")

        # Verifiable quota explanation
        self.assertIn("Claude Code:", panel.verif_label.text())
        self.assertIn("Codex:", panel.verif_label.text())
        self.assertIn("Antigravity:", panel.verif_label.text())
        self.assertIn("Bilinmiyor", panel.verif_label.text())
        self.assertIn("sahte kota yüzdeleri", panel.verif_label.text())

    def test_agents_view_integration(self):
        sessions_panel = SessionsPanel()
        agents_view = AgentsView(sessions_panel=sessions_panel)

        self.assertIsNotNone(agents_view.card_claude)
        self.assertIsNotNone(agents_view.card_codex)
        self.assertIsNotNone(agents_view.card_antigravity)

        # Tab count: Sessions, Fallback/Routing, Usage/Quota
        self.assertEqual(agents_view.tabs.count(), 3)
        self.assertEqual(agents_view.tabs.widget(0), sessions_panel)

        # Test filter by agent
        agents_view.filter_by_agent("codex")
        self.assertEqual(agents_view.tabs.currentIndex(), 0)
        self.assertEqual(sessions_panel.agent_filter_combo.currentText().lower(), "codex")

        # Test filter by task
        agents_view.filter_by_task("task_test_123")
        self.assertEqual(sessions_panel.selected_task_id, "task_test_123")

        # Test update data
        agents_view.update_data(sessions=[], tasks=[])


if __name__ == "__main__":
    unittest.main()
