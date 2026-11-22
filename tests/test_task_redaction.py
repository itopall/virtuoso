"""Display-time redaction helper for task result/error text (#70)."""

import copy
import unittest
from pathlib import Path

from virtuoso.core.redaction import ContextRedactor
from virtuoso.core.task_redaction import (
    TASK_REDACTION_FAILED,
    TASK_TEXT_FIELDS,
    WORKSPACE_TEXT_FIELDS,
    redact_task_fields,
    redact_task_text,
    redact_workspace_fields,
)

SECRET = "sk-ant-api03-unitsecretvalue0001"
NOISY = f"ANTHROPIC_API_KEY={SECRET}\nagent finished"
URL_SECRET = "ghp_UnitUrlSecretToken123456789"
BEARER_SECRET = "eyJhbGciOiJIUzI1NiJ9.UnitBearerPayload.UnitSig999"
WORKSPACE_NOISY = (
    f"fatal: unable to access 'https://ci-bot:{URL_SECRET}@github.com/org/repo.git/': "
    "The requested URL returned error: 403\n"
    f"Authorization: Bearer {BEARER_SECRET}\n"
    "git worktree add failed"
)
LOG_PATTERN = (
    r"\AWARNING:virtuoso\.core\.task_redaction:"
    r"Task text redaction failed; value withheld \(length=\d+\)\Z"
)

ARCHITECTURE_NOTE = (
    "Web task JSON, task list, dashboard, live and observability views redact "
    "`result`, `error`, `last_error_message` and `last_error` in full with "
    "`ConservativeContextRedactor` before display; the stored task record stays raw."
)
WORKSPACE_ARCHITECTURE_NOTE = (
    "Workspace `last_error` (task JSON `workspace`/`workspaces[]`, "
    "`GET /workspaces`, Decision Trace) is redacted the same way before display; "
    "stored workspace records stay raw."
)


class RaisingRedactor(ContextRedactor):
    def redact_text(self, value, *, max_chars):
        raise RuntimeError(f"cannot redact {value}")

    def redact_mapping(self, value, *, max_chars):
        raise RuntimeError("unused")


class RecordingRedactor(ContextRedactor):
    def __init__(self):
        self.calls = []

    def redact_text(self, value, *, max_chars):
        self.calls.append((value, max_chars))
        return f"<custom-redacted:{len(value)}>"

    def redact_mapping(self, value, *, max_chars):
        raise RuntimeError("unused")


class TaskRedactionUnitTests(unittest.TestCase):
    def test_pinned_constants(self):
        self.assertEqual(
            TASK_TEXT_FIELDS, ("result", "error", "last_error_message", "last_error")
        )
        self.assertEqual(TASK_REDACTION_FAILED, "[REDACTED: redaction failed]")

    def test_architecture_note_pinned(self):
        lines = (Path(__file__).resolve().parents[1] / "ARCHITECTURE.md").read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertIn(ARCHITECTURE_NOTE, lines)

    def test_workspace_architecture_note_pinned(self):
        lines = (Path(__file__).resolve().parents[1] / "ARCHITECTURE.md").read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertIn(WORKSPACE_ARCHITECTURE_NOTE, lines)
        self.assertEqual(
            lines[lines.index(ARCHITECTURE_NOTE) + 2], WORKSPACE_ARCHITECTURE_NOTE
        )

    def test_none_and_empty_are_preserved(self):
        self.assertIsNone(redact_task_text(None))
        self.assertEqual(redact_task_text(""), "")
        payload = {key: None for key in TASK_TEXT_FIELDS}
        payload["error"] = ""
        self.assertEqual(redact_task_fields(payload), payload)

    def test_each_field_is_redacted_and_other_keys_untouched(self):
        payload = {key: NOISY for key in TASK_TEXT_FIELDS}
        payload["description"] = NOISY
        payload["nested"] = {"result": NOISY}
        output = redact_task_fields(payload)
        for key in TASK_TEXT_FIELDS:
            with self.subTest(field=key):
                self.assertNotIn(SECRET, output[key])
                self.assertIn("ANTHROPIC_API_KEY=[REDACTED]", output[key])
                self.assertIn("agent finished", output[key])
        self.assertEqual(output["description"], NOISY)
        self.assertIs(output["nested"], payload["nested"])

    def test_input_is_not_mutated(self):
        payload = {key: NOISY for key in TASK_TEXT_FIELDS}
        payload["status"] = "failed"
        before = copy.deepcopy(payload)
        output = redact_task_fields(payload)
        self.assertEqual(payload, before)
        self.assertIsNot(output, payload)

    def test_long_values_are_not_truncated(self):
        clean = "step ok\n" * 500
        self.assertEqual(len(clean), 4000)
        self.assertEqual(redact_task_text(clean), clean)
        tail_secret = clean[: 4000 - len(NOISY)] + NOISY
        self.assertEqual(len(tail_secret), 4000)
        redacted = redact_task_text(tail_secret)
        self.assertIsNotNone(redacted)
        assert redacted is not None
        self.assertNotIn(SECRET, redacted)
        self.assertTrue(redacted.startswith(clean[: 4000 - len(NOISY)]))
        self.assertTrue(redacted.endswith("ANTHROPIC_API_KEY=[REDACTED]\nagent finished"))

    def test_failure_is_closed_and_logs_only_length(self):
        with self.assertLogs("virtuoso.core.task_redaction", "WARNING") as logs:
            self.assertEqual(
                redact_task_text(NOISY, redactor=RaisingRedactor()), TASK_REDACTION_FAILED
            )
            output = redact_task_fields(
                {"result": NOISY, "status": "ok"}, redactor=RaisingRedactor()
            )
        self.assertEqual(output, {"result": TASK_REDACTION_FAILED, "status": "ok"})
        self.assertEqual(len(logs.output), 2)
        for line in logs.output:
            with self.subTest(line=line):
                self.assertRegex(line, LOG_PATTERN)
                self.assertIn(f"(length={len(NOISY)})", line)
                self.assertNotIn(SECRET, line)
                self.assertNotIn("agent finished", line)
                self.assertNotIn("cannot redact", line)

    def test_workspace_fields_redaction(self):  # R0
        self.assertEqual(WORKSPACE_TEXT_FIELDS, ("last_error",))
        payload = {
            "workspace_id": "ws_001",
            "status": "invalid",
            "branch": "virtuoso/task/abc/attempt-1",
            "last_error": WORKSPACE_NOISY,
            "extra": WORKSPACE_NOISY,
        }
        before = copy.deepcopy(payload)
        output = redact_workspace_fields(payload)
        self.assertEqual(payload, before)
        self.assertIsNot(output, payload)
        self.assertNotIn(URL_SECRET, output["last_error"])
        self.assertNotIn(BEARER_SECRET, output["last_error"])
        self.assertIn("https://[REDACTED]@github.com/org/repo.git/", output["last_error"])
        self.assertIn("Authorization: Bearer [REDACTED]", output["last_error"])
        self.assertIn("git worktree add failed", output["last_error"])
        self.assertEqual(output["extra"], WORKSPACE_NOISY)
        self.assertEqual(output["workspace_id"], "ws_001")

        with self.subTest(case="none_and_empty"):
            self.assertEqual(
                redact_workspace_fields({"last_error": None, "status": "ready"}),
                {"last_error": None, "status": "ready"},
            )
            self.assertEqual(
                redact_workspace_fields({"last_error": "", "status": "ready"}),
                {"last_error": "", "status": "ready"},
            )

        with self.subTest(case="long_text_not_truncated"):
            prefix = "git stderr line\n" * 240
            tail_secret = prefix + WORKSPACE_NOISY
            self.assertGreater(len(tail_secret), 3800)
            long_out = redact_workspace_fields({"last_error": tail_secret})
            self.assertNotIn(URL_SECRET, long_out["last_error"])
            self.assertNotIn(BEARER_SECRET, long_out["last_error"])
            self.assertTrue(long_out["last_error"].startswith(prefix))
            self.assertTrue(long_out["last_error"].endswith("git worktree add failed"))

        with self.subTest(case="custom_redactor_forwarded"):
            custom = RecordingRedactor()
            custom_out = redact_workspace_fields(
                {"last_error": "clean error", "status": "invalid"}, redactor=custom
            )
            self.assertEqual(custom.calls, [("clean error", len("clean error"))])
            self.assertEqual(
                custom_out["last_error"], f"<custom-redacted:{len('clean error')}>"
            )

        with self.subTest(case="fail_closed_logs_only_length"):
            with self.assertLogs("virtuoso.core.task_redaction", "WARNING") as logs:
                failed_out = redact_workspace_fields(
                    {"last_error": WORKSPACE_NOISY, "status": "invalid"},
                    redactor=RaisingRedactor(),
                )
            self.assertEqual(
                failed_out,
                {"last_error": TASK_REDACTION_FAILED, "status": "invalid"},
            )
            self.assertEqual(len(logs.output), 1)
            line = logs.output[0]
            self.assertRegex(line, LOG_PATTERN)
            self.assertIn(f"(length={len(WORKSPACE_NOISY)})", line)
            self.assertNotIn(URL_SECRET, line)
            self.assertNotIn(BEARER_SECRET, line)
            self.assertNotIn("git worktree add failed", line)
            self.assertNotIn("cannot redact", line)


if __name__ == "__main__":
    unittest.main()
