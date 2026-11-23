"""Adjacent-secret redaction guards and regression tests (#80).

Secrets in this file are fake fixtures.
"""

import time
import unittest

from test_redaction_bounds import GOLDEN
from virtuoso.core.redaction import ConservativeContextRedactor


def redact(value: str, max_chars: int | None = None) -> str:
    bound = max_chars if max_chars is not None else max(1, len(value))
    return ConservativeContextRedactor().redact_text(value, max_chars=bound)


class AdjacentSecretGuardTests(unittest.TestCase):
    """Behavior that must remain green both before and after #80."""

    def test_issue80_false_positive_corpus_stays_readable(self) -> None:
        corpus = (
            # Issue #80 FP corpus (6 cases)
            "nonbearer configuration12345",
            "the forbearer passwords list",
            "risk-assessment-report-2026-final",
            "deauthorization: pending_review",
            "reauthorization=granted_by_admin",
            "ghp_ looks like ghp_ but deghp_abcdefghijklmnopqrstuvwxyz",
            # Additional realistic FP corpus
            "cupbearer ceremony2026",
            "NONBEARER CONFIGURATION12345",
            "DEAUTHORIZATION: pending_review",
            "preauthorization=required_by_policy",
            "task-live-execution-report-2026",
            "disk-usage-threshold-monitor",
            "flask-sqlalchemy-migration-v2",
            "degithub_pat_abcdefghijklmnopqrstuvwxyz",
            "commit 12345678901234:" + "a" * 35,
        )
        for value in corpus:
            with self.subTest(value=value):
                self.assertEqual(redact(value), value)

    def test_existing_golden_outputs_stay_exact(self) -> None:
        bot = "123456789:AAHabcdefghijklmnopqrstuvwxyz1234567"
        cases = {
            **GOLDEN,
            # RedactionCoverageTests cases
            "OPENAI_API_KEY: abcdef": "OPENAI_API_KEY=[REDACTED]",
            "CLAUDE_CODE_OAUTH_TOKEN=abc123": "CLAUDE_CODE_OAUTH_TOKEN=[REDACTED]",
            '{"api_key": "abc123"}': '{"api_key=[REDACTED]"}',
            "using sk-proj-abcdefghijklmnop1234 now": "using [REDACTED] now",
            "token=abc;next": "token=[REDACTED];next",
            "input_tokens=1234 output_tokens: 55": "input_tokens=1234 output_tokens: 55",
            "task-sk-1 is fine": "task-sk-1 is fine",
            "tokenizer ready": "tokenizer ready",
            # RedactionGapTests cases
            f"bot token {bot} used": "bot token [REDACTED] used",
            f"GET https://api.telegram.org/bot{bot}/getMe": (
                "GET https://api.telegram.org/bot[REDACTED]/getMe"
            ),
            "proxy-authorization: Digest abcdef": "proxy-authorization: Digest [REDACTED]",
            '{"Authorization": "Token abc123"}': '{"Authorization": "Token [REDACTED]"}',
            "Authorization: rawvalue": "Authorization: [REDACTED]",
            '{"password": "correct horse battery", "user": "bob"}': (
                '{"password=[REDACTED]", "user": "bob"}'
            ),
            "secret='two words' end": "secret=[REDACTED]' end",
            "basic functionality works fine": "basic functionality works fine",
            "authorization flow documented": "authorization flow documented",
            "at 2026-11-15T12:34:56 elapsed 12345678:12": (
                "at 2026-11-15T12:34:56 elapsed 12345678:12"
            ),
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(redact(value), expected)

    def test_known_token_performance_on_one_megabyte_input(self) -> None:
        # Generous CI threshold; guards against catastrophic backtracking in K4 lookaheads.
        max_seconds = 5.0
        cases = (
            ("ghp_1mb", "ghp_" + "a" * (1024 * 1024), "[REDACTED]"),
            ("xghp_1mb", "xghp_" + "a" * (1024 * 1024), "xghp_" + "a" * (1024 * 1024)),
            (
                "xgithub_pat_1mb",
                "xgithub_pat_" + "a" * (1024 * 1024),
                "xgithub_pat_" + "a" * (1024 * 1024),
            ),
        )
        for label, payload, expected in cases:
            with self.subTest(label=label):
                started = time.monotonic()
                out = redact(payload, max_chars=len(payload))
                elapsed = time.monotonic() - started
                self.assertEqual(out, expected)
                self.assertLess(elapsed, max_seconds)


if __name__ == "__main__":
    unittest.main()
