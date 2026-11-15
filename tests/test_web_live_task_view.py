"""Live task view: canonical task/timeline/log data, refresh only while active, redacted logs."""

import unittest

from fastapi.testclient import TestClient

import test_reviews_snapshot as _review_fixture
from test_authorization import policy
from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.configuration import Settings
from virtuoso.core.authorization import (
    AuthorizationService,
    Principal,
    PrincipalSource,
    PrincipalType,
)
from virtuoso.core.models import ExecutionResult
from virtuoso.core.redaction import ConservativeContextRedactor
from virtuoso.core.task_service import CoordinationService
from web_legacy_fixture import legacy_create_app as create_app

SECRETS = (
    "sk-ant-api03-livesecretvalue0001",
    "sk-proj-livesecretvalue000000002",
    "oauthsecretvalue0003",
    "plainpassword0004",
)
NOISY_OUTPUT = (
    f"ANTHROPIC_API_KEY={SECRETS[0]}\n"
    f"OPENAI_API_KEY: {SECRETS[1]}\n"
    f"CLAUDE_CODE_OAUTH_TOKEN={SECRETS[2]}\n"
    f'{{"password": "{SECRETS[3]}"}}\n'
    "input_tokens=1234\n"
    "<script>alert(1)</script>\n"
    "agent finished"
)
REFRESH = '<meta http-equiv="refresh"'


class WebLiveTaskViewTests(unittest.TestCase):
    # Imported as a module so the loader does not collect that suite twice.
    setUp = _review_fixture.ReviewSnapshotTests.setUp
    tearDown = _review_fixture.ReviewSnapshotTests.tearDown
    execute = _review_fixture.ReviewSnapshotTests.execute

    def client(self, service=None, **overrides):
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
            **overrides,
        )
        return TestClient(create_app(settings=settings, service=service or self.service))

    def noisy_agent(self):
        original = self.adapter.execute

        # Same signature as WritingAdapter.execute: the orchestrator inspects it.
        def execute(task_path, project_path, *, control=None, execution_path=None):
            result = original(
                task_path, project_path, control=control, execution_path=execution_path
            )
            return ExecutionResult(True, result.agent, 0, stdout=NOISY_OUTPUT)

        self.adapter.execute = execute

    def test_completed_task_shows_run_outcome_events_and_logs_without_refresh(self):
        submission, detail = self.execute()
        workspace_id = detail.workspaces[0].workspace_id
        client = self.client()
        page = client.get(f"/tasks/demo/{submission.task_id}/live")
        self.assertEqual(page.status_code, 200)
        self.assertIn("text/html", page.headers["content-type"])
        body = page.text
        self.assertNotIn(REFRESH, body)
        self.assertIn('data-status="succeeded" data-active="false"', body)
        for section in ("live-run", "live-outcome", "live-events", "live-logs"):
            self.assertIn(f'id="{section}"', body)
        self.assertIn("<th>Active agent</th><td>writer</td>", body)
        self.assertIn("<th>Attempt / retries</th><td>1 / 0</td>", body)
        self.assertIn("pass=passed", body)
        self.assertIn("Task created", body)
        self.assertIn("=== Attempt 1 | Agent: writer", body)
        self.assertIn(f"/workspaces/demo/{workspace_id}/diff", body)
        self.assertIn(f'href="/#task-{submission.task_id}"', body)

        client.post(f"/workspaces/demo/{workspace_id}/snapshot", data={"response_mode": "html"})
        client.post(f"/tasks/demo/{submission.task_id}/accept", data={"response_mode": "html"})
        body = client.get(f"/tasks/demo/{submission.task_id}/live").text
        snapshot = self.service.get_task("demo", submission.task_id).to_dict()["workspace"]["snapshot_commit"]
        self.assertIn(snapshot, body)
        self.assertIn("accepted", body)

    def test_active_task_refreshes_and_dashboard_links_live_view(self):
        submission = self.service.submit_task("waiting", project_name="demo")
        client = self.client()
        body = client.get(f"/tasks/demo/{submission.task_id}/live").text
        self.assertIn(f'{REFRESH} content="5">', body)
        self.assertIn('data-status="queued" data-active="true"', body)
        self.assertIn("Auto-refreshing every 5s", body)
        dashboard = client.get("/").text
        self.assertIn(f'<a href="/tasks/demo/{submission.task_id}/live">Live view</a>', dashboard)
        self.assertNotIn(REFRESH, dashboard, "dashboard must not reload over open forms")

    def test_logs_are_redacted_and_escaped_in_page_and_json(self):
        self.noisy_agent()
        submission, _ = self.execute()
        client = self.client()
        page = client.get(f"/tasks/demo/{submission.task_id}/live").text
        api = client.get(f"/tasks/demo/{submission.task_id}/logs").text
        for secret in SECRETS:
            with self.subTest(secret=secret):
                self.assertNotIn(secret, page)
                self.assertNotIn(secret, api)
        self.assertIn("ANTHROPIC_API_KEY=[REDACTED]", page)
        self.assertIn("input_tokens=1234", page)
        self.assertIn("agent finished", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)

    def test_events_need_observability_read_and_task_read_is_required(self):
        submission, _ = self.execute()
        reader = Principal("operator:reader", PrincipalType.OPERATOR, "Reader", PrincipalSource.WEB, True)
        outsider = Principal("operator:outsider", PrincipalType.OPERATOR, "Outsider", PrincipalSource.WEB, True)
        authorization = AuthorizationService(policy(
            [(reader, ("reader",), ("*",)), (outsider, ("outsider",), ("*",))],
            {"reader": ["task.read"], "outsider": ["supervisor.read"]},
        ))

        def service():
            return CoordinationService(
                repository_root=self.root,
                projects_root=self.projects,
                agent_registry=AgentRegistry.from_file(default_agent_config_path()),
                authorization=authorization,
            )

        page = self.client(service=service(), web_principal="operator:reader").get(
            f"/tasks/demo/{submission.task_id}/live"
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn("Not authorized to read execution events.", page.text)
        self.assertIn("=== Attempt 1", page.text)

        denied = self.client(service=service(), web_principal="operator:outsider").get(
            f"/tasks/demo/{submission.task_id}/live"
        )
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(denied.headers["content-type"].startswith("text/html"))
        self.assertIn("403 · Yetki yok", denied.text)
        self.assertNotIn("=== Attempt", denied.text)

    def test_unknown_task_is_404(self):
        response = self.client().get("/tasks/demo/task_missing/live")
        self.assertEqual(response.status_code, 404)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        self.assertIn('<a href="/#task-task_missing">', response.text)


class RedactionCoverageTests(unittest.TestCase):
    def redact(self, value):
        return ConservativeContextRedactor().redact_text(value, max_chars=1000)

    def test_prefixed_environment_names_and_provider_tokens(self):
        cases = {
            "ANTHROPIC_API_KEY=sk-ant-x1234567890abcdef": "ANTHROPIC_API_KEY=[REDACTED]",
            "OPENAI_API_KEY: abcdef": "OPENAI_API_KEY=[REDACTED]",
            "CLAUDE_CODE_OAUTH_TOKEN=abc123": "CLAUDE_CODE_OAUTH_TOKEN=[REDACTED]",
            '{"api_key": "abc123"}': '{"api_key=[REDACTED]"}',
            "using sk-proj-abcdefghijklmnop1234 now": "using [REDACTED] now",
            "token=abc;next": "token=[REDACTED];next",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(self.redact(value), expected)

    def test_counters_and_ordinary_words_stay_readable(self):
        for value in ("input_tokens=1234 output_tokens: 55", "task-sk-1 is fine", "tokenizer ready"):
            with self.subTest(value=value):
                self.assertEqual(self.redact(value), value)


if __name__ == "__main__":
    unittest.main()
