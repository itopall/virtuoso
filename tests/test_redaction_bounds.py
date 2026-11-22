"""Length bound of ConservativeContextRedactor.redact_text (#72).

Text within the bound is redacted whole and never cut, so #70 (task text) and
#68 (read-only report) keep their exact output. Secrets are fake.
"""

import json
import unittest

from virtuoso.core.read_only_report import REDACTION_WINDOW_CHARS, build_read_only_report
from virtuoso.core.redaction import REDACTION_OVERSCAN_CHARS, ConservativeContextRedactor
from virtuoso.core.task_redaction import redact_task_text

TOKEN = "Zq7Xw9LmPk2Rt"

# Pinned on master @ 20c1703; the first case grows past its input length.
GOLDEN = {
    "Bearer abcdefgh": "Bearer [REDACTED]",
    "ANTHROPIC_API_KEY=sk-ant-x1234567890abcdef": "ANTHROPIC_API_KEY=[REDACTED]",
    "Authorization: Basic dXNlcjpwYXNzd29yZA==": "Authorization: Basic [REDACTED]",
    "clone https://bob:pw@host/x": "clone https://[REDACTED]@host/x",
    "a\n-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIB": "a\n[REDACTED PRIVATE KEY]",
    "input_tokens=12 tokenizer ready": "input_tokens=12 tokenizer ready",
}


def redact(value, max_chars):
    return ConservativeContextRedactor().redact_text(value, max_chars=max_chars)


# #81: read-only report window edge. A Bearer token is cut 7 characters in at a
# chosen offset of stdout; large closed private keys before it shrink the
# redacted text so the cut can land inside the display limits.
EDGE = " Bearer " + TOKEN[:7]
PEM_HEAD = "-----BEGIN RSA PRIVATE KEY-----\n"
PEM_FOOT = "\n-----END RSA PRIVATE KEY-----"
SCAN_END = REDACTION_WINDOW_CHARS + REDACTION_OVERSCAN_CHARS


def closed_pem(body_chars):
    return PEM_HEAD + "M" * body_chars + PEM_FOOT


def split_at(prefix, offset):
    """stdout whose first ``offset`` characters end with a cut Bearer token."""
    fill = offset - len(prefix) - len(EDGE)
    assert fill >= 0, fill
    return prefix + "a" * fill + EDGE + TOKEN[7:] + "\n" + "z" * 50_000


SHRINKING_PREFIXES = {
    "one closed PEM ~250k": closed_pem(250_000),
    "60 closed PEMs x4300": closed_pem(4300) * 60,
    "one closed PEM ~261k": closed_pem(261_000),
}
UNCLOSED_PEM = PEM_HEAD + "M" * 250_000
KEY_BODY = "M" * 64


def report_text(stdout):
    return build_read_only_report({"attempt": 1, "success": True, "stdout": stdout}, 1).text


class RedactionBoundPreservationTests(unittest.TestCase):
    def test_task_text_output_is_unchanged(self):
        for value, expected in GOLDEN.items():
            with self.subTest(value=value):
                self.assertEqual(redact_task_text(value), expected)
        self.assertIsNone(redact_task_text(None))
        self.assertEqual(redact_task_text(""), "")

    def test_read_only_report_output_is_unchanged(self):
        self.assertEqual(REDACTION_WINDOW_CHARS, 262_144)
        for value, expected in GOLDEN.items():
            with self.subTest(value=value):
                report = build_read_only_report({"attempt": 1, "success": True, "stdout": value}, 1)
                self.assertEqual(report.text, expected)
        empty = build_read_only_report({"attempt": 1, "success": True, "stdout": ""}, 1)
        self.assertEqual(empty.text, "")

    def test_read_only_report_redacts_only_its_window(self):
        stdout = "a" * REDACTION_WINDOW_CHARS + " Bearer " + TOKEN
        report = build_read_only_report({"attempt": 1, "success": True, "stdout": stdout}, 1)
        self.assertEqual(report.text, "a" * REDACTION_WINDOW_CHARS)

    def test_text_within_bound_is_redacted_whole_and_not_cut(self):
        for value, expected in GOLDEN.items():
            for max_chars in (len(value), 1000):
                with self.subTest(value=value, max_chars=max_chars):
                    self.assertEqual(redact(value, max_chars), expected)

    def test_text_exactly_at_bound_is_redacted_whole_and_not_cut(self):
        # len(text) == max_chars belongs to the in-bound branch: the marker may
        # grow the output past the bound and must not be cut.
        value = "Bearer abcdefgh"
        out = redact(value, len(value))
        self.assertEqual(out, "Bearer [REDACTED]")
        self.assertGreater(len(out), len(value))

    def test_empty_text_and_non_positive_bound(self):
        self.assertEqual(redact("", 1), "")
        for max_chars in (0, -1):
            with self.subTest(max_chars=max_chars):
                with self.assertRaisesRegex(ValueError, "Redaction bound must be positive"):
                    redact("", max_chars)

    def test_patterns_already_safe_at_the_bound_stay_safe(self):
        cases = (
            ("x password=hunter2hunter2", 18, "hunter2"),
            ("Authorization: Basic dXNlcjpwYXNzd29yZA==", 25, "dXNl"),
            ("-----BEGIN EC PRIVATE KEY-----\n" + "A" * 500, 100, "AAAA"),
        )
        for value, max_chars, secret in cases:
            with self.subTest(value=value[:30]):
                out = redact(value, max_chars)
                self.assertNotIn(secret, out)
                # Redacted whole, then cut: the cut may split the marker itself.
                self.assertTrue(redact(value, len(value)).startswith(out), out)

    def test_secret_cut_at_the_scan_window_end_does_not_slide_into_view(self):
        # A large private key shrinks to a short marker; a Bearer token cut at
        # the far end of the scanned text must not become visible.
        max_chars, overscan = 1000, 4096
        pem = "-----BEGIN RSA PRIVATE KEY-----" + "Q" * 4440 + "-----END RSA PRIVATE KEY-----"
        filler = "f" * (max_chars + overscan - len(pem) - len(" Bearer ") - 7)
        value = pem + filler + " Bearer " + TOKEN + "tail" * 10
        self.assertNotIn(TOKEN[:7], redact(value, max_chars))

    def test_input_slightly_over_the_bound_keeps_the_bound(self):
        self.assertEqual(redact("a" * 1010, 1000), "a" * 1000)

    def test_config_backup_secret_check_still_detects_secret_values(self):
        # pilot_operations compares redact_text(rendered, max_chars=len) with rendered.
        clean = json.dumps({"name": "demo", "timeout": 900}, sort_keys=True)
        dirty = json.dumps({"remote": "https://bob:pw@host/x"}, sort_keys=True)
        self.assertEqual(redact(clean, len(clean)), clean)
        self.assertNotEqual(redact(dirty, len(dirty)), dirty)


class RedactionBoundLeakTests(unittest.TestCase):
    def test_bearer_split_at_bound_is_not_leaked(self):
        value = "x" * 9 + " Bearer " + TOKEN
        out = redact(value, len(value) - len(TOKEN) + 7)
        self.assertNotIn(TOKEN[:7], out)

    def test_known_tokens_split_at_bound_are_not_leaked(self):
        cases = (
            ("x ghp_A1b2C3d4E5f6G7h8I9j0K1", 25, "A1b2C3d4E5f6G7h8I9j"),
            ("x github_pat_A1b2C3d4E5f6G7h8I9j0K1", 32, "A1b2C3d4E5f6G7h8I9j"),
            ("x sk-abcDEF123456ghiJKL", 20, "abcDEF123456ghi"),
            ("x 123456789:" + "A" * 35, 41, "A" * 29),
            ("x https://bob:S3cretPassw0rd@host/x", 24, "S3cretPass"),
        )
        for value, max_chars, leaked in cases:
            with self.subTest(value=value):
                self.assertNotIn(leaked, redact(value, max_chars))

    def test_output_is_bounded_when_input_exceeds_bound(self):
        # Cut-then-redact let "Bearer abcdefgh" grow to 17 characters.
        value = "Bearer abcdefgh and more text"
        self.assertLessEqual(len(redact(value, 15)), 15)


class ReadOnlyReportWindowEdgeGuardTests(unittest.TestCase):
    """Behaviour that holds before and after #81."""

    def test_unclosed_private_key_past_the_window_shows_nothing_of_it(self):
        out = report_text(split_at(UNCLOSED_PEM, REDACTION_WINDOW_CHARS))
        self.assertNotIn(TOKEN[:7], out)
        self.assertNotIn(KEY_BODY, out)

    def test_stdout_within_the_window_is_redacted_whole(self):
        token_at_end = "a" * (REDACTION_WINDOW_CHARS - len(" Bearer " + TOKEN)) + " Bearer " + TOKEN
        shrunk = closed_pem(250_000) + " Bearer " + TOKEN
        shrunk += "a" * (REDACTION_WINDOW_CHARS - len(shrunk))
        for stdout in (token_at_end, shrunk, "analysis\nBearer abcdefghij\nline 3"):
            with self.subTest(length=len(stdout)):
                self.assertLessEqual(len(stdout), REDACTION_WINDOW_CHARS)
                self.assertEqual(report_text(stdout), redact(stdout, len(stdout)))
        self.assertEqual(len(token_at_end), REDACTION_WINDOW_CHARS)

    def test_long_stdout_without_secrets_keeps_the_full_window(self):
        stdout = "x" * (SCAN_END + 1000)
        self.assertEqual(report_text(stdout), "x" * REDACTION_WINDOW_CHARS)

    def test_secret_cut_at_the_scan_end_does_not_slide_into_view(self):
        for name, prefix in SHRINKING_PREFIXES.items():
            with self.subTest(name):
                self.assertNotIn(TOKEN[:7], report_text(split_at(prefix, SCAN_END)))


class ReadOnlyReportWindowEdgeLeakTests(unittest.TestCase):
    def test_secret_cut_at_the_window_end_does_not_slide_into_view(self):
        for name, prefix in SHRINKING_PREFIXES.items():
            with self.subTest(name):
                out = report_text(split_at(prefix, REDACTION_WINDOW_CHARS))
                self.assertNotIn(TOKEN[:7], out)


if __name__ == "__main__":
    unittest.main()
