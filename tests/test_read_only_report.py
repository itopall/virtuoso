"""#68: bounded, redacted read-only task report in Telegram /status and the Web task detail.

Tasks run through a real CoordinationService over a temporary git project with a
scripted fake adapter: no model call, no network, no real runtime state.
"""

import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

import test_reviews_snapshot as _review_fixture
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.configuration import Settings
from virtuoso.core.models import ExecutionResult, TaskStatus
from virtuoso.core.task_service import CoordinationService
from virtuoso.gateways import telegram
from web_legacy_fixture import legacy_create_app as create_app

OPERATOR = 4242
SENTINEL = "STDOUT-SENTINEL-68"
READ_ONLY = ("research.perform",)


class ScriptedAdapter:
    """Returns the queued (success, stdout) results; writes a file when asked to."""

    def __init__(self, results, *, write=False):
        self.results = list(results)
        self.write = write
        self.calls = 0

    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        self.calls += 1
        if self.write:
            (Path(execution_path) / f"change-{self.calls}.txt").write_text("changed\n")
        success, stdout = self.results.pop(0)
        return ExecutionResult(
            success,
            "worker",
            0 if success else 1,
            stdout=stdout,
            stderr="" if success else "agent failed",
            error_type=None if success else "nonzero_exit",
        )


class ReportFixture(unittest.TestCase):
    setUp_review = _review_fixture.ReviewSnapshotTests.setUp
    tearDown = _review_fixture.ReviewSnapshotTests.tearDown

    def setUp(self):
        self.setUp_review()

    def service_for(self, adapter):
        definition = AgentDefinition(
            "worker", "tests.fakes:FakeAdapter", "Worker", True, "fake", 5,
            capabilities=(
                AgentTaskCapability.CODE_MODIFY,
                AgentTaskCapability.RESEARCH_PERFORM,
            ),
        )
        registry = AgentRegistry([definition], default_agent="worker")
        registry.register_instance(definition, adapter)
        return CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
            workspace_mode="worktree",
            workspace_manager=self.manager,
            validation_pipeline=self.service.validation_pipeline,
            event_outbox_retry_seconds=0,
        )

    def run_task(self, *results, read_only=True, write=None):
        """Submit one task and execute it; returns (service, task_id)."""
        adapter = ScriptedAdapter(results, write=(not read_only) if write is None else write)
        service = self.service_for(adapter)
        submission = service.submit_task(
            "inspect", project_name="demo",
            required_capabilities=READ_ONLY if read_only else (),
        )
        service.execute_task("demo", submission.task_id)
        return service, submission.task_id

    def telegram(self, handler, service, *args):
        message = SimpleNamespace(reply_text=mock.AsyncMock())
        update = SimpleNamespace(effective_user=SimpleNamespace(id=OPERATOR), message=message)
        context = SimpleNamespace(
            args=list(args),
            application=SimpleNamespace(bot_data={
                "settings": SimpleNamespace(allowed_user_id=OPERATOR, telegram_default_agent=None),
                "coordination": service,
            }),
        )
        with mock.patch.object(telegram, "_principal", return_value=self.principal):
            asyncio.run(handler(update, context))
        return [call.args[0] for call in message.reply_text.await_args_list]

    def web(self, service):
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
        )
        return TestClient(create_app(settings=settings, service=service))

    def formatted(self, service, task_id):
        return telegram._format_task(service.find_task(task_id).to_dict())


class UnchangedBehaviourGuardTests(ReportFixture):
    """Green before and after #68: no report outside succeeded read-only tasks."""

    def test_mutating_task_status_reply_is_unchanged(self):
        service, task_id = self.run_task((True, SENTINEL), read_only=False)
        self.assertEqual(service.find_task(task_id).state.status, TaskStatus.SUCCEEDED)
        replies = self.telegram(telegram.status, service, task_id)
        self.assertEqual(replies, [self.formatted(service, task_id)])
        self.assertNotIn(SENTINEL, replies[0])

    def test_mutating_task_web_detail_has_no_report(self):
        service, task_id = self.run_task((True, SENTINEL), read_only=False)
        client = self.web(service)
        payload = client.get(f"/tasks/demo/{task_id}").json()
        self.assertNotIn("read_only_report", payload)
        page = client.get(f"/tasks/demo/{task_id}/live").text
        self.assertNotIn('id="live-report"', page)

    def test_failed_read_only_task_shows_no_report(self):
        service, task_id = self.run_task((False, SENTINEL))
        self.assertEqual(service.find_task(task_id).state.status, TaskStatus.FAILED)
        replies = self.telegram(telegram.status, service, task_id)
        self.assertEqual(replies, [self.formatted(service, task_id)])
        client = self.web(service)
        self.assertNotIn("read_only_report", client.get(f"/tasks/demo/{task_id}").json())
        self.assertNotIn('id="live-report"', client.get(f"/tasks/demo/{task_id}/live").text)

    def test_review_view_stays_plain_task_format_for_read_only_task(self):
        service, task_id = self.run_task((True, SENTINEL))
        self.assertEqual(service.find_task(task_id).state.status, TaskStatus.SUCCEEDED)
        replies = self.telegram(telegram.review_task, service, task_id)
        self.assertEqual(replies, [self.formatted(service, task_id)])
        self.assertNotIn(SENTINEL, replies[0])


if __name__ == "__main__":
    unittest.main()
