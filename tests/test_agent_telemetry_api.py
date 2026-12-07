"""Agent telemetry and CLI probe live behind the daemon API, redacted (#91)."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test_reviews_snapshot as _review_fixture
from test_web_live_task_view import SECRETS
from virtuoso.agents.environment import AgentEnvironmentPolicy
from virtuoso.configuration import Settings
from virtuoso.core.agent_telemetry import (
    DISABLED_BADGE,
    QUOTA_SHORT_MAX_CHARS,
    TaskTelemetryInput,
    aggregate_agent_telemetry,
    apply_registry_state,
    apply_run_home_login,
    empty_agent_stats,
    probe_agent_cli,
)
from virtuoso.core.authorization import (
    AuthorizationDenied,
    Principal,
    PrincipalSource,
    PrincipalType,
)
from virtuoso.core.models import ExecutionResult
from web_legacy_fixture import legacy_create_app as create_app

SECRET_LINE = f"ERROR: usage limit reached ANTHROPIC_API_KEY={SECRETS[0]}"
AGY_TOKEN = ".gemini/antigravity-cli/antigravity-oauth-token"


def _assert_no_secret(case, payload):
    text = json.dumps(payload, ensure_ascii=False)
    for secret in SECRETS:
        case.assertNotIn(secret, text)


class AggregateTelemetryTests(unittest.TestCase):
    def test_model_is_unknown_without_run_evidence(self):
        """#221: no per-agent guessed model name."""
        stats = empty_agent_stats()
        self.assertEqual({agent: item["model"] for agent, item in stats.items()},
                         {agent: None for agent in stats})

    def test_quota_message_is_redacted(self):
        payload = aggregate_agent_telemetry([
            TaskTelemetryInput(
                task_id="task_1",
                project="demo",
                attempts=[{
                    "attempt": 1,
                    "agent": "claude-code",
                    "error_type": "quota",
                    "stdout": "",
                    "stderr": SECRET_LINE + "\n",
                    "finished_at": "2026-11-04T19:33:59Z",
                }],
            )
        ])
        _assert_no_secret(self, payload)
        event = payload["quota_events"][0]
        self.assertIn("usage limit", event["message"])
        self.assertIn("[REDACTED", event["message"])
        self.assertIn("[REDACTED", payload["agent_stats"]["claude-code"]["past_quota_event"])

    def test_short_quota_text_is_redacted_before_it_is_cut(self):
        # The secret straddles the short display bound: cutting first would
        # leave a fragment no pattern matches.
        prefix = "usage limit " + "x" * (QUOTA_SHORT_MAX_CHARS - 27)
        line = f"{prefix} {SECRETS[1]}"
        self.assertLess(len(prefix), QUOTA_SHORT_MAX_CHARS)
        self.assertGreater(len(line), QUOTA_SHORT_MAX_CHARS)
        payload = aggregate_agent_telemetry([
            TaskTelemetryInput(
                task_id="task_1",
                project="demo",
                attempts=[{"attempt": 1, "agent": "codex", "error_type": "quota", "stderr": line}],
            )
        ])
        stats = payload["agent_stats"]["codex"]
        for secret in SECRETS:
            for size in range(8, len(secret) + 1):
                self.assertNotIn(secret[:size], stats["last_error"])
                self.assertNotIn(secret[:size], stats["past_quota_event"])

    def test_non_quota_output_is_not_returned(self):
        payload = aggregate_agent_telemetry([
            TaskTelemetryInput(
                task_id="task_1",
                project="demo",
                attempts=[{"attempt": 1, "agent": "codex", "stdout": f"token {SECRETS[2]}", "stderr": ""}],
            )
        ])
        _assert_no_secret(self, payload)
        self.assertEqual(payload["quota_events"], [])


class RunHomeLoginProbeTests(unittest.TestCase):
    """#172: the host CLI may read a keyring login a run home never gets."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.home = self.base / "home"
        (self.home / ".codex").mkdir(parents=True)
        (self.home / ".codex" / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
        self.host_logged_in = {
            "available": True, "logged_in": True, "auth_desc": "Logged in using ChatGPT",
            "auth_status": "Logged in using ChatGPT", "status_badge": "CLI HAZIR (Oturum Açık)",
        }

    def policy(self, **changes):
        values: dict = dict(path="/usr/bin", home=str(self.home),
                      run_homes_root=str(self.base / "agent-homes"))
        values.update(changes)
        return AgentEnvironmentPolicy(**values)

    def test_keyring_only_login_is_not_a_login_for_run_homes(self):
        result = apply_run_home_login(self.host_logged_in, "codex", self.policy())
        self.assertFalse(result["logged_in"])
        self.assertFalse(result["run_home_login"])
        self.assertIn("keyring", result["auth_desc"])
        self.assertEqual(result["status_badge"], "OTURUM GEREKİYOR (Ajan)")
        self.assertTrue(self.host_logged_in["logged_in"], "the input was changed")

    def test_a_file_login_keeps_the_host_answer(self):
        (self.home / ".codex" / "auth.json").write_text("{}")
        result = apply_run_home_login(self.host_logged_in, "codex", self.policy())
        self.assertTrue(result["logged_in"])
        self.assertTrue(result["run_home_login"])

    def test_a_configured_api_key_is_a_login(self):
        policy = self.policy(credentials=(("codex", ("OPENAI_API_KEY",)),))
        with mock.patch.dict("os.environ", {"OPENAI_API_KEY": "configured"}):
            result = apply_run_home_login(self.host_logged_in, "codex", policy)
        self.assertTrue(result["run_home_login"])

    def test_a_configured_but_unset_credential_is_no_login(self):
        (self.home / ".codex" / "auth.json").write_text("{}")
        policy = self.policy(credentials=(("codex", ("OPENAI_API_KEY",)),))
        with mock.patch.dict("os.environ", {}, clear=True):
            result = apply_run_home_login(self.host_logged_in, "codex", policy)
        self.assertFalse(result["logged_in"])

    def test_unchanged_without_run_homes_or_for_other_agents(self):
        for agent, policy in (
            ("codex", self.policy(run_homes_root=None)),
            ("codex", None),
            ("unknown-cli", self.policy()),
        ):
            self.assertEqual(apply_run_home_login(self.host_logged_in, agent, policy),
                             self.host_logged_in)
        missing = {"available": False, "logged_in": False}
        self.assertEqual(apply_run_home_login(missing, "codex", self.policy()), missing)

    def test_agy_keyring_login_without_agy_home_is_no_login(self):
        # #207: the host agy is logged in through the keyring; no token file.
        for agent in ("antigravity", "agy"):
            result = apply_run_home_login(self.host_logged_in, agent, self.policy())
            self.assertFalse(result["logged_in"], agent)
            self.assertFalse(result["run_home_login"], agent)

    def test_agy_home_with_a_file_login_is_a_login(self):
        agy_home = self.base / "agy-home"
        token = agy_home / AGY_TOKEN
        token.parent.mkdir(parents=True)
        token.write_text("{}")
        policy = self.policy(credentials=(("agy", ("AGY_HOME",)),))
        with mock.patch.dict("os.environ", {"AGY_HOME": str(agy_home)}):
            result = apply_run_home_login(self.host_logged_in, "antigravity", policy)
        self.assertTrue(result["logged_in"])
        self.assertTrue(result["run_home_login"])

    def test_agy_home_without_a_token_is_no_login_even_with_one_at_home(self):
        host_token = self.home / AGY_TOKEN
        host_token.parent.mkdir(parents=True)
        host_token.write_text("{}")
        (self.base / "agy-home").mkdir()
        policy = self.policy(credentials=(("agy", ("AGY_HOME",)),))
        with mock.patch.dict("os.environ", {"AGY_HOME": str(self.base / "agy-home")}):
            result = apply_run_home_login(self.host_logged_in, "antigravity", policy)
        self.assertFalse(result["run_home_login"])


class RegistryStateBadgeTests(unittest.TestCase):
    """#207: the probe badge follows the agent policy, not a fixed string."""

    def registry(self):
        from virtuoso.agents.registry import AgentDefinition, AgentRegistry

        return AgentRegistry([
            AgentDefinition("claude-code", "virtuoso.agents.claude:ClaudeAdapter", "Claude", True, "claude", 60),
            AgentDefinition("codex", "virtuoso.agents.codex:CodexAdapter", "Codex", False, "codex", 60),
            AgentDefinition("antigravity", "virtuoso.agents.antigravity:AntigravityAdapter",
                            "Antigravity", True, "agy", 60),
        ], default_agent="claude-code")

    def ready(self):
        return {"available": True, "status_badge": "CLI HAZIR (Oturum Açık)", "badge_color": "#10b981"}

    def test_disabled_agent_shows_disabled_and_enabled_keeps_the_probe(self):
        registry = self.registry()
        for key in ("codex", "openai_codex"):
            self.assertEqual(apply_registry_state(self.ready(), key, registry)["status_badge"],
                             DISABLED_BADGE)
        for key in ("antigravity", "agy", "claude-code"):
            self.assertEqual(apply_registry_state(self.ready(), key, registry), self.ready())

    def test_no_registry_or_unknown_agent_leaves_the_probe(self):
        self.assertEqual(apply_registry_state(self.ready(), "codex", None), self.ready())
        self.assertEqual(apply_registry_state(self.ready(), "other", self.registry()), self.ready())
        self.assertEqual(apply_registry_state(self.ready(), "codex", object()), self.ready())

    def test_installed_agy_probe_is_no_longer_fixed_disabled(self):
        run = mock.Mock(return_value=SimpleNamespace(stdout="1.5.25\n", stderr=""))
        result = probe_agent_cli("antigravity", which=lambda name: f"/opt/{name}", run=run)
        self.assertNotEqual(result["status_badge"], DISABLED_BADGE)


class ProbeAgentCliTests(unittest.TestCase):
    def test_probe_output_is_redacted_and_bounded(self):
        def run(argv, **kwargs):
            if argv[1:] == ["--version"]:
                return SimpleNamespace(stdout=f"codex 1.0 OPENAI_API_KEY={SECRETS[1]}\n", stderr="")
            return SimpleNamespace(stdout=f"Logged in OPENAI_API_KEY={SECRETS[1]} " + "y" * 500, stderr="")

        result = probe_agent_cli("codex", which=lambda name: f"/opt/{name}", run=run)
        _assert_no_secret(self, result)
        self.assertTrue(result["logged_in"])
        self.assertLessEqual(len(result["auth_desc"]), 203)

    def test_probe_exception_text_is_not_shown(self):
        def run(argv, **kwargs):
            raise OSError(f"boom {SECRETS[3]}")

        result = probe_agent_cli("claude-code", which=lambda name: f"/opt/{name}", run=run)
        _assert_no_secret(self, result)
        self.assertEqual(result["version"], "Hata: OSError")
        self.assertEqual(result["auth_desc"], "Oturum durumu okunamadı")

    def test_missing_cli_runs_nothing(self):
        run = mock.Mock()
        result = probe_agent_cli("claude-code", which=lambda name: None, run=run)
        self.assertFalse(result["available"])
        run.assert_not_called()


class AgentTelemetryApiTests(unittest.TestCase):
    setUp = _review_fixture.ReviewSnapshotTests.setUp
    tearDown = _review_fixture.ReviewSnapshotTests.tearDown

    def client(self):
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
        )
        from fastapi.testclient import TestClient

        return TestClient(create_app(settings=settings, service=self.service))

    def failed_task(self, stderr):
        original = self.adapter.execute

        def execute(task_path, project_path, *, control=None, execution_path=None):
            result = original(task_path, project_path, control=control, execution_path=execution_path)
            return ExecutionResult(False, result.agent, 1, stdout="", stderr=stderr)

        self.adapter.execute = execute
        try:
            submission = self.service.submit_task("change", project_name="demo")
            self.service.execute_task("demo", submission.task_id)
        finally:
            self.adapter.execute = original
        return submission.task_id

    def test_telemetry_endpoint_reads_projects_root_and_redacts(self):
        task_id = self.failed_task(SECRET_LINE + "\n")
        # The daemon reads its configured projects root, not the process CWD.
        with mock.patch("os.getcwd", side_effect=AssertionError("cwd used")):
            response = self.client().get("/agents/telemetry")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        for secret in SECRETS:
            self.assertNotIn(secret, response.text)
        self.assertEqual(body["projects"], ["demo"])
        event = next(item for item in body["quota_events"] if item["task_id"] == task_id)
        self.assertIn("[REDACTED", event["message"])
        self.assertTrue(body["routing_decisions"])

    def test_telemetry_skips_projects_the_principal_cannot_read(self):
        self.failed_task(SECRET_LINE + "\n")
        agent = Principal("agent:worker", PrincipalType.AGENT, "Worker", PrincipalSource.AGENT, True)
        payload = self.service.get_agent_telemetry(principal=agent)
        self.assertEqual(payload["projects"], [])
        self.assertEqual(payload["quota_events"], [])

    def test_probe_endpoint_runs_in_daemon(self):
        fake = {"available": True, "cli_status": "Kurulu (1.0)"}
        with mock.patch("virtuoso.core.agent_telemetry.probe_agent_cli", return_value=fake) as probe:
            response = self.client().get("/agents/codex/probe")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"agent": "codex", **fake})
        probe.assert_called_once_with("codex")

    def test_probe_endpoint_applies_the_run_home_login_check(self):
        fake = {"available": True, "logged_in": True}
        checked = {"available": True, "logged_in": False, "run_home_login": False}
        with mock.patch("virtuoso.core.agent_telemetry.probe_agent_cli", return_value=fake), \
                mock.patch("virtuoso.core.agent_telemetry.apply_run_home_login",
                           return_value=checked) as check:
            response = self.client().get("/agents/codex/probe")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"agent": "codex", **checked})
        self.assertEqual(check.call_args.args[:2], (fake, "codex"))

    def test_probe_endpoint_rejects_unknown_agent(self):
        with mock.patch("virtuoso.core.agent_telemetry.probe_agent_cli") as probe:
            response = self.client().get("/agents/rm-rf/probe")
        self.assertEqual(response.status_code, 400)
        probe.assert_not_called()

    def test_probe_requires_supervisor_read(self):
        agent = Principal("agent:worker", PrincipalType.AGENT, "Worker", PrincipalSource.AGENT, True)
        with mock.patch("virtuoso.core.agent_telemetry.probe_agent_cli") as probe:
            with self.assertRaises(AuthorizationDenied):
                self.service.probe_agent_cli("codex", principal=agent)
        probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
