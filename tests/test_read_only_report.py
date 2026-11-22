"""#68: bounded, redacted read-only task report in Telegram /status and the Web task detail.

Tasks run through a real CoordinationService over a temporary git project with a
scripted fake adapter: no model call, no network, no real runtime state.
"""

import asyncio
import dataclasses
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

import test_reviews_snapshot as _review_fixture
from test_authorization import policy
from test_redaction_bounds import (
    KEY_BODY,
    SCAN_END,
    SHRINKING_PREFIXES,
    TOKEN,
    UNCLOSED_PEM,
    split_at,
)
from test_web_live_task_view import NOISY_OUTPUT, SECRETS
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.configuration import Settings
from virtuoso.core.authorization import (
    AuthorizationDenied,
    AuthorizationService,
    Principal,
    PrincipalSource,
    PrincipalType,
)
from virtuoso.core.models import ExecutionResult, TaskStatus
from virtuoso.core.read_only_report import (
    REDACTION_WINDOW_CHARS,
    ReadOnlyReport,
    bound_utf16,
    utf16_units,
)
from virtuoso.core.task_service import CoordinationService
from virtuoso.gateways import telegram
from virtuoso.storage.filesystem import atomic_write_json
from virtuoso.storage.task_store import TaskStore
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


class ReadOnlyReportServiceTests(ReportFixture):
    def report(self, service, task_id, details=None):
        return service.get_read_only_report(
            details or service.find_task(task_id), principal=self.principal
        )

    def latest_run(self, service, task_id):
        records, _ = TaskStore(self.project).scan_runs(task_id)
        return max(records, key=lambda item: item.state.attempt)

    def attempt_path(self, task_id, attempt=1):
        record = TaskStore(self.project).get_task(task_id)
        return record.state_path.parent / "attempts" / f"attempt_{attempt:03d}.json"

    def test_succeeded_read_only_task_reports_latest_attempt_stdout(self):
        service, task_id = self.run_task((True, f"analysis\n{SENTINEL}"))
        self.assertEqual(
            self.report(service, task_id), ReadOnlyReport(1, f"analysis\n{SENTINEL}")
        )

    def test_report_is_redacted(self):
        service, task_id = self.run_task((True, NOISY_OUTPUT))
        text = self.report(service, task_id).text
        for secret in SECRETS:
            with self.subTest(secret=secret):
                self.assertNotIn(secret, text)
        self.assertIn("ANTHROPIC_API_KEY=[REDACTED]", text)
        self.assertIn("agent finished", text)

    def test_empty_stdout_is_an_empty_report(self):
        service, task_id = self.run_task((True, ""))
        self.assertEqual(self.report(service, task_id), ReadOnlyReport(1, ""))

    def test_only_the_redaction_window_is_read(self):
        tail = "TAIL-BEYOND-WINDOW"
        stdout = f"Bearer {'a' * 40}\n" + "x" * REDACTION_WINDOW_CHARS + tail
        service, task_id = self.run_task((True, stdout))
        text = self.report(service, task_id).text
        self.assertTrue(text.startswith("Bearer [REDACTED]\n"), text[:40])
        self.assertNotIn(tail, text)
        self.assertLessEqual(len(text), REDACTION_WINDOW_CHARS)

    def test_no_report_unless_task_succeeded(self):
        failed_service, failed = self.run_task((False, SENTINEL))
        self.assertIsNone(self.report(failed_service, failed))
        queued = failed_service.submit_task(
            "later", project_name="demo", required_capabilities=READ_ONLY
        ).task_id
        self.assertEqual(failed_service.find_task(queued).state.status, TaskStatus.QUEUED)
        self.assertIsNone(self.report(failed_service, queued))
        # Requeued after a succeeded run (e.g. rework): the run alone is not enough.
        service, task_id = self.run_task((True, SENTINEL))
        record = TaskStore(self.project).get_task(task_id)
        state = record.state.to_dict()
        state["status"] = TaskStatus.QUEUED.value
        atomic_write_json(record.state_path, state)
        self.assertIsNone(self.report(service, task_id))

    def test_no_report_for_mutating_requirements(self):
        for required in ((), ("code.modify",), ("research.perform", "code.modify")):
            with self.subTest(required=required):
                adapter = ScriptedAdapter([(True, SENTINEL)], write=True)
                service = self.service_for(adapter)
                task_id = service.submit_task(
                    "change", project_name="demo", required_capabilities=required
                ).task_id
                service.execute_task("demo", task_id)
                self.assertEqual(service.find_task(task_id).state.status, TaskStatus.SUCCEEDED)
                self.assertIsNone(self.report(service, task_id))

    def test_no_report_without_read_only_requirement_resolution(self):
        service, task_id = self.run_task((True, SENTINEL))
        details = service.find_task(task_id)
        self.assertIsNotNone(self.report(service, task_id, details))
        self.assertIsNone(self.report(
            service, task_id, dataclasses.replace(details, requirement_resolutions=[])
        ))
        empty = dataclasses.replace(
            details.requirement_resolutions[-1], required_capabilities=()
        )
        self.assertIsNone(self.report(
            service, task_id,
            dataclasses.replace(details, requirement_resolutions=[empty]),
        ))

    def test_no_report_unless_run_evidence_says_no_mutation(self):
        for evidence in ("mutation_true", "missing"):
            with self.subTest(evidence=evidence):
                service, task_id = self.run_task((True, SENTINEL))
                run = self.latest_run(service, task_id)
                payload = run.state.to_dict()
                if evidence == "missing":
                    payload["completion_evidence"] = None
                else:
                    payload["completion_evidence"]["mutation_required"] = True
                atomic_write_json(run.state_path, payload)
                self.assertIsNone(self.report(service, task_id))

    def test_no_report_when_attempt_record_is_missing_corrupt_or_mismatched(self):
        cases = {
            "missing": None,
            "corrupt": "{",
            "identity": json.dumps({"attempt": 2, "success": True, "stdout": SENTINEL}),
            "unsuccessful": json.dumps({"attempt": 1, "success": False, "stdout": SENTINEL}),
            "non_string": json.dumps({"attempt": 1, "success": True, "stdout": 7}),
        }
        for name, content in cases.items():
            with self.subTest(case=name):
                service, task_id = self.run_task((True, SENTINEL))
                path = self.attempt_path(task_id)
                path.chmod(0o600)
                if content is None:
                    path.unlink()
                else:
                    path.write_text(content)
                self.assertIsNone(self.report(service, task_id))

    def test_latest_attempt_wins_after_retry(self):
        adapter = ScriptedAdapter([(False, "FIRST-ATTEMPT"), (True, "SECOND-ATTEMPT")])
        service = self.service_for(adapter)
        task_id = service.submit_task(
            "inspect", project_name="demo", required_capabilities=READ_ONLY
        ).task_id
        service.execute_task("demo", task_id)
        service.retry_task("demo", task_id, principal=self.principal)
        service.execute_task("demo", task_id)
        self.assertEqual(adapter.calls, 2)
        self.assertEqual(self.report(service, task_id), ReadOnlyReport(2, "SECOND-ATTEMPT"))

    def test_report_requires_task_read(self):
        service, task_id = self.run_task((True, SENTINEL))
        reader = Principal("operator:reader", PrincipalType.OPERATOR, "Reader", PrincipalSource.WEB, True)
        outsider = Principal("operator:outsider", PrincipalType.OPERATOR, "Outsider", PrincipalSource.WEB, True)
        guarded = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=service.agent_registry,
            authorization=AuthorizationService(policy(
                [(reader, ("reader",), ("*",)), (outsider, ("outsider",), ("*",))],
                {"reader": ["task.read"], "outsider": ["supervisor.read"]},
            )),
        )
        details = guarded.find_task(task_id)
        self.assertEqual(
            guarded.get_read_only_report(details, principal=reader), ReadOnlyReport(1, SENTINEL)
        )
        with self.assertRaises(AuthorizationDenied):
            guarded.get_read_only_report(details, principal=outsider)


class Utf16BoundTests(unittest.TestCase):
    def test_units_and_prefix_never_split_a_surrogate_pair(self):
        self.assertEqual(utf16_units("a😀b"), 4)
        self.assertEqual(bound_utf16("a😀b", 2), "a")
        self.assertEqual(bound_utf16("a😀b", 3), "a😀")
        self.assertEqual(bound_utf16("a😀b", 4), "a😀b")
        self.assertEqual(bound_utf16("", 0), "")


def telegram_marker(shown, total, task_id):
    return (
        f"\n… [truncated: {shown}/{total} chars shown. "
        f"More: Web /tasks/demo/{task_id}/live]"
    )


class TelegramStatusReportTests(ReportFixture):
    def status(self, stdout):
        service, task_id = self.run_task((True, stdout))
        replies = self.telegram(telegram.status, service, task_id)
        self.assertEqual(len(replies), 1, replies)
        return replies[0], self.formatted(service, task_id), task_id

    def test_short_report_is_appended_verbatim(self):
        reply, body, _ = self.status("analysis\nline 2")
        self.assertEqual(
            reply,
            body + "\n\n📄 Report (read-only, attempt 1, redacted):\n" + "analysis\nline 2",
        )

    def test_empty_report_text_is_exact(self):
        reply, body, _ = self.status("")
        self.assertEqual(reply, body + "\n\n📄 Report (read-only, attempt 1): (empty output)")

    def test_long_report_is_truncated_with_exact_marker_within_limit(self):
        stdout = "".join(f"line {index:05d}\n" for index in range(1000))
        reply, body, task_id = self.status(stdout)
        self.assertLess(utf16_units(body), 1900, "fixture body must leave the full 2000 budget")
        self.assertEqual(
            reply,
            body
            + "\n\n📄 Report (read-only, attempt 1, redacted):\n"
            + stdout[:2000]
            + telegram_marker(2000, len(stdout), task_id),
        )
        self.assertLessEqual(utf16_units(reply), 4096)

    def test_secrets_are_redacted(self):
        reply, _, _ = self.status(NOISY_OUTPUT)
        for secret in SECRETS:
            with self.subTest(secret=secret):
                self.assertNotIn(secret, reply)
        self.assertIn("ANTHROPIC_API_KEY=[REDACTED]", reply)
        self.assertIn("agent finished", reply)

    def test_secret_at_the_cut_is_redacted_before_truncation(self):
        token = "S3CRETTOKEN0123456789abcdef"
        stdout = "x" * 1989 + f"\nBearer {token}\nmore"
        reply, body, task_id = self.status(stdout)
        self.assertNotIn("S3C", reply)
        redacted = "x" * 1989 + "\nBearer [REDACTED]\nmore"
        self.assertEqual(
            reply,
            body
            + "\n\n📄 Report (read-only, attempt 1, redacted):\n"
            + redacted[:2000]
            + telegram_marker(2000, len(redacted), task_id),
        )

    def test_limit_is_measured_in_utf16_units(self):
        stdout = "😀" * 3000
        reply, body, task_id = self.status(stdout)
        self.assertEqual(
            reply,
            body
            + "\n\n📄 Report (read-only, attempt 1, redacted):\n"
            + "😀" * 1000
            + telegram_marker(1000, 3000, task_id),
        )
        self.assertLessEqual(utf16_units(reply), 4096)

    def test_window_edge_guards_show_no_secret_fragment(self):
        cases = {"unclosed PEM": split_at(UNCLOSED_PEM, REDACTION_WINDOW_CHARS)}
        for name, prefix in SHRINKING_PREFIXES.items():
            cases[f"{name}, cut at scan end"] = split_at(prefix, SCAN_END)
        for name, stdout in cases.items():
            with self.subTest(name):
                reply, _, _ = self.status(stdout)
                self.assertNotIn(TOKEN[:7], reply)
                self.assertNotIn(KEY_BODY, reply)

    def test_secret_cut_at_the_window_end_is_not_shown(self):
        for name, prefix in SHRINKING_PREFIXES.items():
            with self.subTest(name):
                reply, _, _ = self.status(split_at(prefix, REDACTION_WINDOW_CHARS))
                self.assertNotIn(TOKEN[:7], reply)


class TelegramReportBudgetTests(unittest.TestCase):
    def section(self, body, text):
        return telegram._format_read_only_report(body, ReadOnlyReport(3, text), "demo", "task_x")

    def test_report_budget_shrinks_with_the_body(self):
        text = "r" * 5000
        for size in (0, 1000, 2500, 3500, 3800, 3890, 3990, 4096):
            with self.subTest(body=size):
                body = "b" * size
                self.assertLessEqual(utf16_units(body + self.section(body, text)), max(4096, size))

    def test_partial_budget_shows_what_fits(self):
        body = "b" * 3000
        section = self.section(body, "r" * 5000)
        header = "\n\n📄 Report (read-only, attempt 3, redacted):\n"
        marker = "\n… [truncated: {}/5000 chars shown. More: Web /tasks/demo/task_x/live]"
        shown = 4096 - 3000 - utf16_units(header) - utf16_units(marker.format(5000))
        self.assertEqual(section, header + "r" * shown + marker.format(shown))
        self.assertLessEqual(utf16_units(body + section), 4096)

    def test_too_long_line_when_budget_is_below_minimum(self):
        body = "b" * 3900
        self.assertEqual(
            self.section(body, "r" * 5000),
            "\n\n📄 Report (read-only, attempt 3): too long for Telegram; "
            "see Web /tasks/demo/task_x/live",
        )

    def test_nothing_is_added_when_even_the_notice_does_not_fit(self):
        self.assertEqual(self.section("b" * 4090, "r" * 5000), "")
        self.assertEqual(self.section("b" * 4090, ""), "")


class WebReportTests(ReportFixture):
    def fetch(self, stdout):
        service, task_id = self.run_task((True, stdout))
        client = self.web(service)
        payload = client.get(f"/tasks/demo/{task_id}").json()
        page = client.get(f"/tasks/demo/{task_id}/live").text
        return payload, page

    def test_json_and_live_section_for_short_report(self):
        payload, page = self.fetch("analysis <b>bold</b>")
        self.assertEqual(payload["read_only_report"], {
            "attempt": 1,
            "text": "analysis <b>bold</b>",
            "truncated": False,
            "shown_chars": 20,
            "total_chars": 20,
        })
        self.assertIn(
            '<section id="live-report"><h2>Read-only report</h2>'
            "<p>Redacted; attempt 1; 20 of 20 chars.</p>"
            "<pre>analysis &lt;b&gt;bold&lt;/b&gt;</pre></section>",
            page,
        )
        self.assertLess(page.index('id="live-report"'), page.index('id="live-logs"'))

    def test_secrets_are_redacted_and_html_is_escaped(self):
        payload, page = self.fetch(NOISY_OUTPUT)
        report = payload["read_only_report"]["text"]
        start = page.index('id="live-report"')
        section = page[start:page.index("</section>", start)]
        for secret in SECRETS:
            with self.subTest(secret=secret):
                self.assertNotIn(secret, report)
                self.assertNotIn(secret, section)
        self.assertIn("ANTHROPIC_API_KEY=[REDACTED]", section)
        self.assertNotIn("<script>alert(1)</script>", section)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", section)

    def test_long_report_is_bounded_with_exact_marker(self):
        stdout = "w" * 25_000
        payload, page = self.fetch(stdout)
        self.assertEqual(payload["read_only_report"], {
            "attempt": 1,
            "text": "w" * 20_000,
            "truncated": True,
            "shown_chars": 20_000,
            "total_chars": 25_000,
        })
        self.assertIn(
            "<p>Redacted; attempt 1; 20000 of 25000 chars.</p>"
            "<pre>" + "w" * 20_000 + "\n… [truncated: 20000/25000 chars shown]</pre>",
            page,
        )


    def test_window_edge_guards_show_no_secret_fragment(self):
        cases = {"unclosed PEM": split_at(UNCLOSED_PEM, REDACTION_WINDOW_CHARS)}
        for name, prefix in SHRINKING_PREFIXES.items():
            cases[f"{name}, cut at scan end"] = split_at(prefix, SCAN_END)
        for name, stdout in cases.items():
            with self.subTest(name):
                payload, page = self.fetch(stdout)
                start = page.index('id="live-report"')
                section = page[start:page.index("</section>", start)]
                for shown in (payload["read_only_report"]["text"], section):
                    self.assertNotIn(TOKEN[:7], shown)
                    self.assertNotIn(KEY_BODY, shown)

    def test_long_stdout_total_is_the_full_window(self):
        payload, _ = self.fetch("x" * (SCAN_END + 1000))
        report = payload["read_only_report"]
        self.assertEqual(report["total_chars"], REDACTION_WINDOW_CHARS)
        self.assertEqual(report["shown_chars"], 20_000)


    def test_secret_cut_at_the_window_end_is_not_shown(self):
        for name, prefix in SHRINKING_PREFIXES.items():
            with self.subTest(name):
                payload, page = self.fetch(split_at(prefix, REDACTION_WINDOW_CHARS))
                start = page.index('id="live-report"')
                section = page[start:page.index("</section>", start)]
                self.assertNotIn(TOKEN[:7], payload["read_only_report"]["text"])
                self.assertNotIn(TOKEN[:7], section)


if __name__ == "__main__":
    unittest.main()
