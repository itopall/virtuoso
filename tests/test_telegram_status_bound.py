"""#71: Telegram /status and /review Last error redaction and 4096 UTF-16 bound.

Guard tests (G1-G4) pin existing behavior on short/clean tasks, raw storage,
#68 read-only report behavior, and short ASCII CONTEXT.md.
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from virtuoso.core import task_redaction
from virtuoso.core.models import TaskState, TaskStatus
from virtuoso.core.read_only_report import ReadOnlyReport, utf16_units
from virtuoso.core.task_service import TaskDetails
from virtuoso.gateways import telegram


OPERATOR = 4242


def _make_task_detail(
    *,
    task_id: str = "task_1",
    project: str = "demo",
    status: str = "failed",
    last_error=None,
    changed_files=None,
    routing_reason=None,
    required_capabilities=None,
    preferred_capabilities=None,
    validation_summary=None,
    validation_checks=None,
    review_reason=None,
    reviewer_routing_reason=None,
) -> dict:
    return {
        "id": task_id,
        "project": project,
        "status": status,
        "routing_mode": "auto",
        "requested_agent": "codex",
        "selected_agent": "codex",
        "current_agent": "codex",
        "routing": {"reason": routing_reason},
        "requirement_resolution": {
            "required_capabilities": list(required_capabilities or []),
            "preferred_capabilities": list(preferred_capabilities or []),
            "policy_fingerprint": "none",
        },
        "goal_id": None,
        "plan_node_id": None,
        "dependency_state": "ready",
        "requirement_suggestions": [],
        "attempt_count": 1,
        "retry_count": 0,
        "active_pid": None,
        "last_heartbeat": None,
        "workspace": {
            "workspace_id": "ws_1",
            "branch": "virtuoso/task_1",
            "status": "completed",
            "changed_files": list(changed_files or []),
            "insertions": 3,
            "deletions": 1,
            "snapshot_commit": "abc1234",
        },
        "validation": {
            "status": "passed",
            "summary": validation_summary,
            "checks": list(validation_checks or []),
        },
        "review": {
            "status": "pending",
            "reason": review_reason,
        },
        "advisory_reviews": [],
        "reviewer_routing": {
            "mode": "auto",
            "selected_reviewer": "claude-code",
            "reason": reviewer_routing_reason,
        },
        "artifact_count": 0,
        "incoming_artifact_count": 0,
        "delegation_proposal_count": 0,
        "active_specialist_count": 0,
        "publish_ready": False,
        "publish": {
            "status": "not proposed",
            "target_branch": None,
        },
        "last_error": last_error,
    }


def _task_record(detail: dict):
    state = SimpleNamespace(
        id=detail["id"],
        project=detail["project"],
        status=SimpleNamespace(value=detail["status"]),
    )
    return SimpleNamespace(state=state, to_dict=lambda: dict(detail))


class TelegramStatusHarness(unittest.TestCase):
    def setUp(self):
        self.service = mock.MagicMock(name="service")
        self.service.can.return_value = True
        self.service.get_read_only_report.return_value = None
        self.settings = SimpleNamespace(
            allowed_user_id=OPERATOR, telegram_default_agent="codex"
        )
        self.bot_data = {"settings": self.settings, "coordination": self.service}
        patcher = mock.patch.object(
            telegram, "_principal", return_value=mock.sentinel.principal
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_handler(self, handler, *args):
        message = SimpleNamespace(
            reply_text=mock.AsyncMock(),
            caption=None,
            text=None,
            photo=None,
            document=None,
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=OPERATOR),
            message=message,
        )
        context = SimpleNamespace(
            args=list(args),
            application=SimpleNamespace(bot_data=self.bot_data),
        )
        asyncio.run(handler(update, context))
        return [call.args[0] for call in message.reply_text.await_args_list]


class TelegramStatusGuardTests(TelegramStatusHarness):
    """G1-G4: existing behavior that must remain intact."""

    def test_g1_short_clean_task_format_unchanged(self):
        expected_no_error = (
            "Task: task_1\n"
            "Project: demo\n"
            "Status: failed\n"
            "Routing: auto · requested codex\n"
            "Selected/Current: codex / codex\n"
            "Routing reason: matched default capability\n"
            "Requirements: code.modify (default)\n"
            "Preferred: -\n"
            "Policy: none\n"
            "Goal / plan node: - / -\n"
            "Dependency state: ready\n"
            "Advisory suggestion: none · - · 0%\n"
            "Attempts/Retries: 1 / 0\n"
            "PID: -\n"
            "Heartbeat: -\n"
            "Workspace: ws_1\n"
            "Branch: virtuoso/task_1\n"
            "Workspace status: completed\n"
            "Changes: 1 files, +3 -1\n"
            "Product files: app.py (generated runtime artifacts excluded)\n"
            "Validation: passed · all green\n"
            "Validation checks: unit=passed\n"
            "Review: pending\n"
            "Review reason: looks clean\n"
            "AI review: none · - · 0% · 0 findings\n"
            "AI reviewer routing: auto · claude-code · distinct agent\n"
            "Snapshot: abc1234\n"
            "Artifacts: 0 · incoming handoffs: 0\n"
            "Delegations: 0 · active specialists: 0\n"
            "Publish-ready: no\n"
            "Publish: not proposed → -\n"
            "Last error: -"
        )
        detail = _make_task_detail(
            changed_files=["app.py"],
            routing_reason="matched default capability",
            validation_summary="all green",
            validation_checks=[{"name": "unit", "status": "passed"}],
            review_reason="looks clean",
            reviewer_routing_reason="distinct agent",
            last_error=None,
        )
        self.assertEqual(telegram._format_task(detail), expected_no_error)

        detail_with_error = _make_task_detail(
            changed_files=["app.py"],
            routing_reason="matched default capability",
            validation_summary="all green",
            validation_checks=[{"name": "unit", "status": "passed"}],
            review_reason="looks clean",
            reviewer_routing_reason="distinct agent",
            last_error="plain timeout after 30s",
        )
        self.assertEqual(
            telegram._format_task(detail_with_error),
            expected_no_error.replace(
                "Last error: -", "Last error: plain timeout after 30s"
            ),
        )

    def test_g2_task_state_and_details_dict_remain_raw(self):
        raw_error = "boom ANTHROPIC_API_KEY=sk-ant-api03-GUARDRAWSECRET1234567890"
        raw_last_error = "failed Authorization: Bearer guard_raw_bearer_token_987654"
        state = TaskState(
            id="task_raw",
            project="demo",
            status=TaskStatus.FAILED,
            error=raw_error,
            last_error_message=raw_last_error,
        )
        details = TaskDetails(state=state, runs=[])
        payload = details.to_dict()
        self.assertEqual(state.error, raw_error)
        self.assertEqual(state.last_error_message, raw_last_error)
        self.assertEqual(payload["error"], raw_error)
        self.assertEqual(payload["last_error_message"], raw_last_error)
        self.assertEqual(payload["last_error"], raw_last_error)

    def test_g3_read_only_report_behavior_with_large_body_unchanged(self):
        report = ReadOnlyReport(attempt=1, text="A" * 500)

        # Body leaves room for the "too long" line but not >= 200 chars of report text.
        body_for_too_long = "x" * 3950
        section_too_long = telegram._format_read_only_report(
            body_for_too_long, report, "demo", "task_1"
        )
        self.assertEqual(
            section_too_long,
            "\n\n📄 Report (read-only, attempt 1): too long for Telegram; "
            "see Web /tasks/demo/task_1/live",
        )
        self.assertLessEqual(
            utf16_units(body_for_too_long + section_too_long),
            telegram.TELEGRAM_MESSAGE_LIMIT,
        )

        # Body is so large that even the "too long" line does not fit -> dropped.
        body_drops_report = "x" * 4080
        section_dropped = telegram._format_read_only_report(
            body_drops_report, report, "demo", "task_1"
        )
        self.assertEqual(section_dropped, "")

    def test_g4_short_ascii_context_md_unchanged(self):
        self.bot_data["current_project"] = "demo"
        self.service.read_context.return_value = "Short ASCII context\nline 2"
        replies = self.run_handler(telegram.status)
        self.assertEqual(
            replies,
            ["📋 CONTEXT.md (`demo`):\n\nShort ASCII context\nline 2"],
        )


class TelegramStatusRedactionTests(TelegramStatusHarness):
    """R1-R4 and R7 (redaction): Last error is redacted whole before slicing."""

    def test_r1_error_secret_redacted_in_status_and_format_task(self):
        secret = "sk-ant-api03-FAKER1SECRET1234567890abcdef"
        state = TaskState(
            id="task_r1",
            project="demo",
            status=TaskStatus.FAILED,
            error=f"boom ANTHROPIC_API_KEY={secret}",
        )
        details = TaskDetails(state=state, runs=[])
        self.service.find_task.return_value = details

        formatted = telegram._format_task(details.to_dict())
        self.assertNotIn(secret, formatted)
        self.assertIn("[REDACTED]", formatted)

        replies = self.run_handler(telegram.status, "task_r1")
        self.assertEqual(len(replies), 1)
        self.assertNotIn(secret, replies[0])
        self.assertIn("[REDACTED]", replies[0])

    def test_r2_last_error_message_secret_redacted_in_status(self):
        secret = "fake_r2_bearer_token_9876543210"
        state = TaskState(
            id="task_r2",
            project="demo",
            status=TaskStatus.FAILED,
            last_error_message=f"failed Authorization: Bearer {secret}",
        )
        details = TaskDetails(state=state, runs=[])
        self.service.find_task.return_value = details

        replies = self.run_handler(telegram.status, "task_r2")
        self.assertEqual(len(replies), 1)
        self.assertNotIn(secret, replies[0])
        self.assertIn("[REDACTED]", replies[0])

    def test_r3_secret_crossing_500_char_boundary_redacted_whole(self):
        # Bare sk-ant-api03- token needs full suffix to match; slicing [:500]
        # before redaction leaves an unredacted prefix ("sk-ant-api03-B").
        raw = "x" * 485 + " sk-ant-api03-BOUNDARYSECRET9999999999"
        detail = _make_task_detail(last_error=raw)
        formatted = telegram._format_task(detail)
        self.assertNotIn("BOUNDARYSECRET", formatted)
        self.assertNotIn("sk-ant-api03-", formatted)
        self.assertIn("[REDACTED]", formatted)

    def test_r4_redaction_failure_is_fail_closed(self):
        secret = "sk-ant-api03-FAILCLOSEDSECRET1234567890"
        detail = _make_task_detail(last_error=f"ANTHROPIC_API_KEY={secret}")
        with mock.patch.object(
            task_redaction._DEFAULT_REDACTOR,
            "redact_text",
            side_effect=RuntimeError("redactor boom"),
        ):
            formatted = telegram._format_task(detail)
        self.assertNotIn(secret, formatted)
        self.assertIn("Last error: [REDACTED: redaction failed]", formatted)

    def test_r7_review_redacts_last_error(self):
        secret = "sk-ant-api03-FAKER7REVIEWSECRET1234567890"
        detail = _make_task_detail(last_error=f"ANTHROPIC_API_KEY={secret}")
        self.service.find_task.return_value = _task_record(detail)
        replies = self.run_handler(telegram.review_task, "task_1")
        self.assertEqual(len(replies), 1)
        self.assertNotIn(secret, replies[0])
        self.assertIn("[REDACTED]", replies[0])


class TelegramStatusUtf16BoundTests(TelegramStatusHarness):
    """R5-R8, exact 4096/4097 boundary tests, and exact marker pinning."""

    def test_named_field_limit_constant(self):
        self.assertEqual(telegram.TELEGRAM_STATUS_FIELD_LIMIT, 500)

    def test_r5_long_changed_files_bounded_and_preserves_last_error(self):
        files = [f"src/module_{i:03d}/handler.py" for i in range(150)]
        detail = _make_task_detail(
            changed_files=files,
            last_error="visible_tail_error_r5",
        )
        self.service.find_task.return_value = _task_record(detail)
        replies = self.run_handler(telegram.status, "task_1")
        self.assertEqual(len(replies), 1)
        reply = replies[0]
        self.assertLessEqual(utf16_units(reply), telegram.TELEGRAM_MESSAGE_LIMIT)
        self.assertIn("Last error: visible_tail_error_r5", reply)

        product_line = next(
            line for line in reply.splitlines() if line.startswith("Product files: ")
        )
        prefix = "Product files: "
        suffix = " (generated runtime artifacts excluded)"
        self.assertTrue(product_line.endswith(suffix))
        value = product_line[len(prefix) : -len(suffix)]
        self.assertLessEqual(utf16_units(value), telegram.TELEGRAM_STATUS_FIELD_LIMIT)
        kept_paths = [part for part in value.split(", ") if not part.startswith("…")]
        remaining = len(files) - len(kept_paths)
        self.assertGreater(remaining, 0)
        self.assertEqual(
            value,
            ", ".join([*kept_paths, f"… (+{remaining} more)"]),
        )

    def test_r5_single_overlong_changed_file_uses_ellipsis_within_budget(self):
        long_path = "a/" + "x" * 4000 + ".py"
        detail = _make_task_detail(
            changed_files=[long_path],
            last_error="tail_ok",
        )
        reply = telegram._format_task(detail)
        self.assertLessEqual(utf16_units(reply), telegram.TELEGRAM_MESSAGE_LIMIT)
        self.assertIn("Last error: tail_ok", reply)

        product_line = next(
            line for line in reply.splitlines() if line.startswith("Product files: ")
        )
        value = product_line[len("Product files: ") : -len(" (generated runtime artifacts excluded)")]
        self.assertEqual(utf16_units(value), telegram.TELEGRAM_STATUS_FIELD_LIMIT)
        self.assertTrue(value.endswith("…"))
        self.assertNotIn("more)", value)

    def test_r6_long_text_fields_and_emoji_bounded_without_splitting_surrogates(self):
        detail = _make_task_detail(
            routing_reason="😀" * 1500,
            validation_summary="🚀" * 1200,
            validation_checks=[
                {"name": f"chk_{i}", "status": "passed"} for i in range(200)
            ],
            review_reason="🔥" * 1200,
            reviewer_routing_reason="✨" * 1200,
        )
        self.service.find_task.return_value = _task_record(detail)
        replies = self.run_handler(telegram.status, "task_1")
        self.assertEqual(len(replies), 1)
        reply = replies[0]
        self.assertLessEqual(utf16_units(reply), telegram.TELEGRAM_MESSAGE_LIMIT)
        reply.encode("utf-16-le")
        reply.encode("utf-8")

        routing_line = next(
            line for line in reply.splitlines() if line.startswith("Routing reason: ")
        )
        routing_val = routing_line[len("Routing reason: ") :]
        self.assertLessEqual(
            utf16_units(routing_val), telegram.TELEGRAM_STATUS_FIELD_LIMIT
        )
        self.assertTrue(routing_val.endswith("…"))

        review_line = next(
            line for line in reply.splitlines() if line.startswith("Review reason: ")
        )
        review_val = review_line[len("Review reason: ") :]
        self.assertLessEqual(
            utf16_units(review_val), telegram.TELEGRAM_STATUS_FIELD_LIMIT
        )
        self.assertTrue(review_val.endswith("…"))

        # len(raw) <= 4096 code points, but utf16_units(raw) > 4096 due to 2-unit emoji.
        emoji_only_detail = _make_task_detail(routing_reason="😀" * 1800)
        raw_emoji = telegram._render_task_body(emoji_only_detail)
        self.assertLessEqual(len(raw_emoji), telegram.TELEGRAM_MESSAGE_LIMIT)
        self.assertGreater(utf16_units(raw_emoji), telegram.TELEGRAM_MESSAGE_LIMIT)
        bounded_emoji = telegram._format_task(emoji_only_detail)
        self.assertLessEqual(
            utf16_units(bounded_emoji), telegram.TELEGRAM_MESSAGE_LIMIT
        )
        bounded_emoji.encode("utf-16-le")

    def test_r7_review_bounds_utf16_and_pins_body_marker(self):
        secret = "sk-ant-api03-FAKER7BOUNDSECRET1234567890"
        detail = _make_task_detail(
            required_capabilities=["cap_" + "z" * 4000],
            last_error=f"ANTHROPIC_API_KEY={secret}",
        )
        self.service.find_task.return_value = _task_record(detail)
        replies = self.run_handler(telegram.review_task, "task_1")
        self.assertEqual(len(replies), 1)
        reply = replies[0]
        self.assertNotIn(secret, reply)
        self.assertLessEqual(utf16_units(reply), telegram.TELEGRAM_MESSAGE_LIMIT)
        self.assertTrue(
            reply.endswith("\n… [truncated. More: Web /tasks/demo/task_1/live]")
        )

    def test_r8_overflow_body_with_report_and_emoji_context_md_bounded(self):
        files = [f"src/file_{i:03d}.py" for i in range(150)]
        detail = _make_task_detail(changed_files=files)
        self.service.find_task.return_value = _task_record(detail)
        self.service.get_read_only_report.return_value = ReadOnlyReport(
            attempt=1, text="R" * 2500
        )
        replies = self.run_handler(telegram.status, "task_1")
        self.assertEqual(len(replies), 1)
        self.assertLessEqual(utf16_units(replies[0]), telegram.TELEGRAM_MESSAGE_LIMIT)

        self.bot_data["current_project"] = "demo"
        self.service.read_context.return_value = "😀" * 3500
        ctx_replies = self.run_handler(telegram.status)
        self.assertEqual(len(ctx_replies), 1)
        self.assertLessEqual(
            utf16_units(ctx_replies[0]), telegram.TELEGRAM_MESSAGE_LIMIT
        )
        self.assertTrue(ctx_replies[0].endswith("\n… [truncated]"))
        ctx_replies[0].encode("utf-16-le")

    def test_exact_4096_unchanged_and_4097_bounded_tier2(self):
        base = _make_task_detail(required_capabilities=["cap"])
        base_len = utf16_units(telegram._format_task(base))
        pad = telegram.TELEGRAM_MESSAGE_LIMIT - base_len

        exact_4096 = _make_task_detail(required_capabilities=["cap" + "a" * pad])
        out_4096 = telegram._format_task(exact_4096)
        self.assertEqual(utf16_units(out_4096), telegram.TELEGRAM_MESSAGE_LIMIT)
        self.assertEqual(out_4096, telegram._render_task_body(exact_4096))
        self.assertNotIn("[truncated", out_4096)

        exact_4097 = _make_task_detail(required_capabilities=["cap" + "a" * (pad + 1)])
        out_4097 = telegram._format_task(exact_4097)
        self.assertLessEqual(utf16_units(out_4097), telegram.TELEGRAM_MESSAGE_LIMIT)
        self.assertTrue(
            out_4097.endswith("\n… [truncated. More: Web /tasks/demo/task_1/live]")
        )

    def test_exact_4096_unchanged_and_4097_bounded_tier1(self):
        base = _make_task_detail(routing_reason="r")
        base_len = utf16_units(telegram._format_task(base))
        pad = telegram.TELEGRAM_MESSAGE_LIMIT - base_len

        exact_4096 = _make_task_detail(routing_reason="r" + "b" * pad)
        out_4096 = telegram._format_task(exact_4096)
        self.assertEqual(utf16_units(out_4096), telegram.TELEGRAM_MESSAGE_LIMIT)
        self.assertEqual(out_4096, telegram._render_task_body(exact_4096))

        exact_4097 = _make_task_detail(routing_reason="r" + "b" * (pad + 1))
        out_4097 = telegram._format_task(exact_4097)
        self.assertLessEqual(utf16_units(out_4097), telegram.TELEGRAM_MESSAGE_LIMIT)
        routing_line = next(
            line for line in out_4097.splitlines() if line.startswith("Routing reason: ")
        )
        routing_val = routing_line[len("Routing reason: ") :]
        self.assertEqual(
            utf16_units(routing_val), telegram.TELEGRAM_STATUS_FIELD_LIMIT
        )
        self.assertTrue(routing_val.endswith("…"))

    def test_body_marker_fallback_when_marker_itself_does_not_fit(self):
        huge_id = "t" * 4100
        detail = _make_task_detail(task_id=huge_id, project="demo")
        out = telegram._format_task(detail)
        self.assertLessEqual(utf16_units(out), telegram.TELEGRAM_MESSAGE_LIMIT)
        self.assertTrue(out.endswith("\n… [truncated]"))
        self.assertNotIn("More: Web", out)

    def test_context_md_exact_4096_unchanged_and_4097_bounded(self):
        self.bot_data["current_project"] = "demo"
        prefix = "📋 CONTEXT.md (`demo`):\n\n"
        # Use 2-unit emoji + ASCII padding to reach exact 4096 and 4097 within 3500 chars.
        remaining = telegram.TELEGRAM_MESSAGE_LIMIT - utf16_units(prefix)
        # 2000 emojis = 4000 UTF-16 units (2000 chars); add ASCII to hit exact 4096.
        ascii_needed = remaining - 4000
        self.assertGreaterEqual(ascii_needed, 0)

        text_4096 = "😀" * 2000 + "a" * ascii_needed
        self.assertLessEqual(len(text_4096), 3500)
        self.service.read_context.return_value = text_4096
        replies_4096 = self.run_handler(telegram.status)
        self.assertEqual(replies_4096, [prefix + text_4096])
        self.assertEqual(utf16_units(replies_4096[0]), telegram.TELEGRAM_MESSAGE_LIMIT)

        text_4097 = text_4096 + "a"
        self.service.read_context.return_value = text_4097
        replies_4097 = self.run_handler(telegram.status)
        self.assertEqual(len(replies_4097), 1)
        self.assertLessEqual(
            utf16_units(replies_4097[0]), telegram.TELEGRAM_MESSAGE_LIMIT
        )
        self.assertTrue(replies_4097[0].endswith("\n… [truncated]"))


if __name__ == "__main__":
    unittest.main()
