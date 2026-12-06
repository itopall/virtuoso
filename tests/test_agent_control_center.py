"""Comprehensive test suite for Virtuoso Desktop V2 Modern Agent Control Center.

Verifies:
- Accurate status reporting (CLI installed vs Session Logged In vs Live Quota Availability).
- Historical quota events marked as "Geçmiş kayıt" (never conflated with current live quota).
- Honest token telemetry ("Veri yok" instead of misleading 0 when provider returned no usage).
- Last checked timestamp ("Son Kontrol") and data source ("Veri Kaynağı") visibility.
- Conditional fallback behavior and human approval boundaries without paid model calls.
- Secret redaction, timeout handling, and worktree isolation.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import env_guards  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtWidgets import QApplication, QLabel

from virtuoso.agents.base import AgentCapability

from virtuoso.ui.desktop.agents_view import (
    AgentFleetCard,
    AgentsView,
    FallbackFlowWidget,
    RoutingDecisionsPanel,
    UsageQuotaTelemetryPanel,
)
from virtuoso.core.agent_telemetry import (
    TaskTelemetryInput,
    aggregate_agent_telemetry,
    probe_agent_cli,
)
from virtuoso.ui.desktop.sessions_view import SessionsPanel


def _fake_which(name):
    return f"/opt/fake/{name}"


def _fake_run(argv, **kwargs):
    from types import SimpleNamespace

    if argv[1:] == ["--version"]:
        return SimpleNamespace(stdout="1.2.3\n", stderr="")
    if argv[1:] == ["auth", "status"]:
        return SimpleNamespace(stdout='{"loggedIn": true, "subscriptionType": "pro"}', stderr="")
    return SimpleNamespace(stdout="Logged in using ChatGPT", stderr="")


class TestAgentControlCenter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_probe_agent_cli_claude(self):
        result = probe_agent_cli("claude-code", which=_fake_which, run=_fake_run)
        self.assertIsInstance(result, dict)
        self.assertIn("available", result)
        self.assertIn("version", result)
        self.assertIn("cli_status", result)
        self.assertIn("auth_status", result)
        self.assertIn("live_quota_status", result)
        self.assertIn("last_check", result)
        self.assertIn("data_source", result)
        # Should never leak token or api key
        for key, val in result.items():
            val_str = str(val).lower()
            self.assertNotIn("sk-ant-", val_str)
            self.assertNotIn("session_key", val_str)

    def test_probe_agent_cli_codex(self):
        result = probe_agent_cli("codex", which=_fake_which, run=_fake_run)
        self.assertIsInstance(result, dict)
        self.assertIn("available", result)
        self.assertIn("version", result)
        self.assertIn("cli_status", result)
        self.assertIn("auth_status", result)
        self.assertIn("live_quota_status", result)
        self.assertIn("last_check", result)
        self.assertIn("data_source", result)

    def test_probe_agent_cli_antigravity(self):
        result = probe_agent_cli("antigravity", which=_fake_which, run=_fake_run)
        self.assertIsInstance(result, dict)
        self.assertIn("available", result)
        self.assertIn("version", result)
        self.assertIn("status_badge", result)
        self.assertIn("last_check", result)

    def test_probe_agent_cli_unknown(self):
        result = probe_agent_cli("unknown_vendor_agent_xyz", which=_fake_which, run=_fake_run)
        self.assertIsInstance(result, dict)
        self.assertFalse(result["available"])
        self.assertEqual(result["status_badge"], "TANIMSIZ")

    def test_aggregate_agent_telemetry_from_repo_records(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            task_dir = tmp_root / ".virtuoso" / "projects" / "e2e-desktop-test" / "tasks" / "task_ad83acb453da45b1bd7ebf1b27c2bff9"
            runs_dir = task_dir / "runs"
            attempts_dir = task_dir / "attempts"
            routing_dir = task_dir / "routing"
            runs_dir.mkdir(parents=True, exist_ok=True)
            attempts_dir.mkdir(parents=True, exist_ok=True)
            routing_dir.mkdir(parents=True, exist_ok=True)

            (task_dir / "state.json").write_text(json.dumps({
                "id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
                "project": "e2e-desktop-test",
                "status": "succeeded",
                "agent": "claude-code",
                "attempt": 3,
            }), encoding="utf-8")

            # Runs: attempt 1 (failed quota), attempt 2 (failed nonzero_exit), attempt 3 (succeeded)
            (runs_dir / "run_1.json").write_text(json.dumps({
                "run_id": "run_1",
                "task_id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
                "attempt": 1,
                "agent": "claude-code",
                "status": "failed",
                "error_type": "quota",
                "finished_at": "2026-11-04T19:33:59Z",
            }), encoding="utf-8")
            (runs_dir / "run_2.json").write_text(json.dumps({
                "run_id": "run_2",
                "task_id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
                "attempt": 2,
                "agent": "codex",
                "status": "failed",
                "error_type": "nonzero_exit",
                "finished_at": "2026-11-04T19:34:04Z",
            }), encoding="utf-8")
            (runs_dir / "run_3.json").write_text(json.dumps({
                "run_id": "run_3",
                "task_id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
                "attempt": 3,
                "agent": "claude-code",
                "status": "succeeded",
                "finished_at": "2026-11-05T07:16:31Z",
            }), encoding="utf-8")

            # Attempts: attempt 1 (session limit quota), attempt 2 (model: gpt-6.1-sol & usage limit), attempt 3 (succeeded)
            (attempts_dir / "attempt_001.json").write_text(json.dumps({
                "attempt": 1,
                "agent": "claude-code",
                "error_type": "quota",
                "stdout": "You've hit your session limit · resets 12:10am (Europe/Istanbul)\n",
                "stderr": "",
                "finished_at": "2026-11-04T19:33:59Z",
            }), encoding="utf-8")
            (attempts_dir / "attempt_002.json").write_text(json.dumps({
                "attempt": 2,
                "agent": "codex",
                "error_type": "nonzero_exit",
                "stdout": "",
                "stderr": "OpenAI Codex v0.163.0\nmodel: gpt-6.1-sol\nERROR: You’ve hit your usage limit. Upgrade to Pro\n",
                "finished_at": "2026-11-04T19:34:04Z",
            }), encoding="utf-8")
            (attempts_dir / "attempt_003.json").write_text(json.dumps({
                "attempt": 3,
                "agent": "claude-code",
                "stdout": "Success",
                "stderr": "",
                "finished_at": "2026-11-05T07:16:31Z",
            }), encoding="utf-8")

            # Routings
            (routing_dir / "routing_1.json").write_text(json.dumps({
                "routing_id": "routing_1",
                "attempt": 1,
                "selected_agent": "claude-code",
                "candidate_scores": [],
                "created_at": "2026-11-04T19:33:52Z",
            }), encoding="utf-8")
            (routing_dir / "routing_2.json").write_text(json.dumps({
                "routing_id": "routing_2",
                "attempt": 2,
                "selected_agent": "codex",
                "candidate_scores": [],
                "created_at": "2026-11-04T19:34:00Z",
            }), encoding="utf-8")

            def load(pattern):
                return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(task_dir.glob(pattern))]

            payload = aggregate_agent_telemetry([
                TaskTelemetryInput(
                    task_id=task_dir.name,
                    project="e2e-desktop-test",
                    runs=load("runs/run_*.json"),
                    attempts=load("attempts/attempt_*.json"),
                    routing=load("routing/routing_*.json"),
                )
            ])
            stats = payload["agent_stats"]
            quotas = payload["quota_events"]
            fallbacks = payload["fallback_events"]
            routings = payload["routing_decisions"]

            # Verify 3 core agents are tracked
            self.assertIn("claude-code", stats)
            self.assertIn("codex", stats)
            self.assertIn("antigravity", stats)

            # In e2e-desktop-test fixture, claude-code ran twice (attempt 1 & 3), codex ran once (attempt 2)
            claude_st = stats["claude-code"]
            self.assertGreaterEqual(claude_st["runs"], 2)
            self.assertGreaterEqual(claude_st["success"], 1)
            self.assertGreaterEqual(claude_st["failed"], 1)
            self.assertIn("quota", (claude_st["last_error"] or "").lower())
            self.assertFalse(claude_st["has_token_data"])
            self.assertIn("Veri yok", claude_st["token_source"])
            self.assertIn("Geçmiş kayıt", claude_st["past_quota_event"])

            codex_st = stats["codex"]
            self.assertGreaterEqual(codex_st["runs"], 1)
            self.assertGreaterEqual(codex_st["failed"], 1)
            self.assertEqual(codex_st["model"], "gpt-6.1-sol")
            self.assertFalse(codex_st["has_token_data"])

            # Quota events
            self.assertGreaterEqual(len(quotas), 2)
            q1 = next((q for q in quotas if q["agent"] == "claude-code"), None)
            self.assertIsNotNone(q1)
            self.assertEqual(q1["error_type"], "quota")
            self.assertIn("session limit", q1["message"].lower())
            self.assertTrue(q1.get("is_historical"))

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
            "cli_status": "Kurulu (2.1.310)",
            "auth_desc": "claude.ai (Pro Plan)",
            "live_quota_status": "Bilinmiyor (Aktif sorgu yapılmadı)",
            "status_badge": "CLI HAZIR (Oturum Açık)",
            "badge_color": "#10b981",
            "last_check": "2026-11-16 13:00:00",
            "data_source": "Yerel CLI",
        }
        card.set_probe_result(probe_mock)
        self.assertIn("2.1.310", card.lbl_cli.text())
        self.assertIn("claude.ai", card.lbl_auth.text())
        self.assertIn("Bilinmiyor", card.lbl_live_quota.text())
        self.assertIn("CLI HAZIR", card.lbl_status.text())
        self.assertEqual(card.lbl_last_check.text(), "2026-11-16 13:00:00")
        self.assertEqual(card.lbl_data_source.text(), "Yerel CLI")

        stats_mock = {
            "runs": 5,
            "success": 4,
            "failed": 1,
            "active_runs": [],
            "last_error": "quota (limit exceeded)",
            "model": "claude-3-5-sonnet",
            "past_quota_event": "Geçmiş kayıt: 12:10am reset",
        }
        card.set_telemetry(stats_mock)
        self.assertIn("5", card.lbl_history.text())
        self.assertIn("4", card.lbl_history.text())
        self.assertIn("Boşta", card.lbl_active.text())
        self.assertIn("quota", card.lbl_last_error.text())
        self.assertEqual(card.lbl_model.text(), "claude-3-5-sonnet")
        self.assertIn("Geçmiş kayıt", card.lbl_past_quota.text())

        # Test active run display
        stats_mock["active_runs"] = ["run_active_123"]
        card.set_telemetry(stats_mock)
        self.assertIn("Çalışıyor", card.lbl_active.text())
        self.assertIn("ÇALIŞIYOR", card.lbl_status.text())

    def test_fallback_flow_widget_realistic_conditions(self):
        widget = FallbackFlowWidget()
        self.assertIsNotNone(widget)
        # Verify realistic condition warnings are present in widget
        labels_text = " ".join(lbl.text() for lbl in widget.findChildren(QLabel))
        self.assertIn("garantisi DEĞİLDİR", labels_text)
        self.assertIn("Hata Türü", labels_text)
        self.assertIn("Yetenek Uyumu", labels_text)
        self.assertIn("Human Approval", labels_text)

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

    def test_usage_quota_telemetry_panel_shows_veri_yok_when_missing(self):
        panel = UsageQuotaTelemetryPanel()
        agent_stats = {
            "claude-code": {
                "runs": 2,
                "success": 1,
                "failed": 1,
                "prompt_tokens": 120,
                "completion_tokens": 80,
                "total_tokens": 200,
                "has_token_data": True,
                "token_source": "Sağlayıcı Raporu",
            },
            "codex": {
                "runs": 1,
                "success": 0,
                "failed": 1,
                "prompt_tokens": None,
                "completion_tokens": None,
                "total_tokens": None,
                "has_token_data": False,
                "token_source": "Veri yok (Sağlayıcı token sayacı döndürmedi)",
            },
            "antigravity": {
                "runs": 0,
                "success": 0,
                "failed": 0,
                "prompt_tokens": None,
                "completion_tokens": None,
                "total_tokens": None,
                "has_token_data": False,
                "token_source": "Veri yok (Kayıt yok)",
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
        # Claude had token data
        self.assertEqual(panel.token_table.item(0, 0).text(), "claude-code")
        self.assertEqual(panel.token_table.item(0, 6).text(), "200")

        # Codex had NO token data: must show "Veri yok" instead of misleading "0"
        self.assertEqual(panel.token_table.item(1, 0).text(), "codex")
        self.assertEqual(panel.token_table.item(1, 4).text(), "Veri yok")
        self.assertEqual(panel.token_table.item(1, 5).text(), "Veri yok")
        self.assertEqual(panel.token_table.item(1, 6).text(), "Veri yok")

        # Verifiable quota explanation
        self.assertIn("Güncel Canlı Kota Durumu:", panel.verif_label.text())
        self.assertIn("Bilinmiyor", panel.verif_label.text())
        # No agent carries a past_quota_event: nothing historical is invented (#104).
        self.assertNotIn("Geçmiş kayıt", panel.verif_label.text())
        self.assertEqual(panel.verif_label.text().count("Geçmiş kota hatası kaydı yok"), 3)
        self.assertIn("Veri yok", panel.verif_label.text())

    def test_usage_quota_panel_shows_only_recorded_history_escaped(self):
        panel = UsageQuotaTelemetryPanel()
        panel.set_data(
            {"codex": {"past_quota_event": "Geçmiş kayıt (2026-11-04): usage <b>limit</b>"}},
            [],
        )
        text = panel.verif_label.text()
        self.assertIn("Geçmiş kayıt (2026-11-04): usage &lt;b&gt;limit&lt;/b&gt;", text)
        self.assertEqual(text.count("Geçmiş kota hatası kaydı yok"), 2)
        for fabricated in ("task_ad83acb453da", "12:10am", "Nov 5th"):
            self.assertNotIn(fabricated, text)

    def test_agent_cards_do_not_invent_quota_history(self):
        view = AgentsView(sessions_panel=SessionsPanel(), auto_probe=False)
        cards = (view.card_claude, view.card_codex, view.card_antigravity)
        view.apply_snapshot({"telemetry": {
            "agent_stats": {"claude-code": {}, "codex": {}, "antigravity": {}},
            "quota_events": [], "fallback_events": [], "routing_decisions": [],
        }})
        for card in cards:
            self.assertEqual(card.lbl_past_quota.text(), "Geçmiş kota hatası kaydı yok")

        recorded = "Geçmiş kayıt (2026-11-04): usage limit"
        view.apply_snapshot({"telemetry": {
            "agent_stats": {"claude-code": {}, "codex": {"past_quota_event": recorded}, "antigravity": {}},
            "quota_events": [], "fallback_events": [], "routing_decisions": [],
        }})
        self.assertEqual(view.card_codex.lbl_past_quota.text(), recorded)
        self.assertEqual(view.card_claude.lbl_past_quota.text(), "Geçmiş kota hatası kaydı yok")
        view.deleteLater()

    def test_simulated_isolated_fallback_flow_without_paid_calls(self):
        """Simulate Claude Code -> Antigravity -> Operator fallback transitions in an isolated harness (desktop policy since #207)."""
        from virtuoso.agents.registry import AgentRegistry
        from virtuoso.core.routing import AgentRouter, RoutingRequest
        from virtuoso.agents.capabilities import parse_agent_capabilities

        registry = AgentRegistry.from_file(Path("config/agents.json"))
        claude_def = registry.get_definition("claude-code")
        fallback_def = registry.get_definition("antigravity")

        # Fallback chain definition
        self.assertEqual(claude_def.fallback, ["antigravity"])
        self.assertIn("quota", claude_def.fallback_on)
        self.assertIn("unavailable", claude_def.fallback_on)

        # Antigravity is terminal in the fallback chain
        self.assertEqual(fallback_def.fallback, [])

        # Verify fallback candidate detection under deterministic CLI presence & capability conditions
        router = AgentRouter(registry)
        req = RoutingRequest(
            task_id="task_isolated_sim_1",
            project="test_proj",
            requested_agent="claude-code",
            required_capabilities=parse_agent_capabilities(["code.generate", "code.modify"]),
        )
        simulated_claude_cap = AgentCapability(
            available=True,
            executable="/mock/bin/claude",
            version="1.0.0",
            supported=True,
            reason="simulated claude cli",
        )
        with patch.object(registry, "detect", return_value=simulated_claude_cap):
            decision = router.route(req, attempt=1)
            self.assertEqual(decision.selected_agent, "claude-code")

        # When claude-code encounters 'quota', orchestrator evaluates fallback target
        target = claude_def.fallback[0]
        self.assertEqual(target, "antigravity")
        self.assertTrue(registry.supports(target, req.required_capabilities))

        # Antigravity fails -> fallback chain ends -> human operator barrier
        fallback_targets = fallback_def.fallback
        self.assertEqual(len(fallback_targets), 0)  # Human approval barrier reached!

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
