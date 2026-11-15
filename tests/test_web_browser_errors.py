"""V1 Task 2: browser output hygiene.

- Browser requests (HTML routes, or forms with response_mode=html) get an
  escaped, redacted HTML error page with the original status; every other
  caller keeps the unchanged JSON error body.
- The canonical redactor covers bare Telegram bot tokens, Authorization
  header credentials, PEM private keys and quoted values with spaces.
"""

import unittest
from unittest import mock

from fastapi.testclient import TestClient

from virtuoso.configuration import Settings
from virtuoso.core.authorization import AuthorizationDenied
from virtuoso.core.redaction import ConservativeContextRedactor
from virtuoso.storage.review_store import InvalidReviewTransition
from virtuoso.storage.task_store import TaskNotFoundError
from web_legacy_fixture import legacy_create_app

HTML = {"response_mode": "html"}
ACCEPT = "/tasks/demo/task_1/accept"
HOSTILE = '<script>alert(1)</script> password=hunter2 Authorization: Basic dXNlcjpwYXNz'


class BrowserErrorPageTests(unittest.TestCase):
    def setUp(self):
        self.service = mock.MagicMock(name="CoordinationService")
        self.service.can.return_value = True
        settings = Settings.from_environment({
            "VIRTUOSO_REPOSITORY_ROOT": "/tmp/virtuoso-browser-errors",
            "VIRTUOSO_PROJECTS_ROOT": "/tmp/virtuoso-browser-errors/p",
        })
        self.client = TestClient(
            legacy_create_app(settings=settings, service=self.service),
            raise_server_exceptions=False, follow_redirects=False,
        )

    def assertBrowserPage(self, response, status, heading):
        self.assertEqual(response.status_code, status, response.text)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn("location", response.headers)
        self.assertIn(f"<h1>{status} · {heading}</h1>", response.text)
        self.assertIn('<a href="/">Kontrol Merkezine dön</a>', response.text)

    def assertJson(self, response, status):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.headers["content-type"], "application/json")
        return response.json()

    def test_each_mapped_error_renders_a_page_in_browser_mode_and_json_otherwise(self):
        cases = (
            (InvalidReviewTransition("already reviewed"), 409, "İşlem şu anda yapılamıyor"),
            (ValueError("bad input"), 400, "Geçersiz istek"),
            (TaskNotFoundError("task_1"), 404, "Bulunamadı"),
            (AuthorizationDenied("no"), 403, "Yetki yok"),
        )
        for error, status, heading in cases:
            with self.subTest(status=status):
                self.service.review_task.side_effect = error
                page = self.client.post(ACCEPT, data=HTML)
                self.assertBrowserPage(page, status, heading)
                self.assertIn('<a href="/#task-task_1">Görev satırına git</a>', page.text)
                self.assertIn("detail", self.assertJson(self.client.post(ACCEPT), status))

    def test_detail_is_escaped_and_redacted(self):
        self.service.review_task.side_effect = InvalidReviewTransition(HOSTILE)
        page = self.client.post(ACCEPT, data=HTML)
        self.assertBrowserPage(page, 409, "İşlem şu anda yapılamıyor")
        self.assertNotIn("<script>", page.text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page.text)
        self.assertNotIn("hunter2", page.text)
        self.assertNotIn("dXNlcjpwYXNz", page.text)
        # The JSON API contract is unchanged: callers get the raw detail.
        self.assertEqual(self.assertJson(self.client.post(ACCEPT), 409)["detail"], HOSTILE)

    def test_missing_form_fields_are_listed_in_browser_mode(self):
        page = self.client.post("/upload", data=HTML)
        self.assertBrowserPage(page, 422, "Eksik veya geçersiz form alanı")
        self.assertIn("agent", page.text)
        self.assertIn("description", page.text)
        self.assertIsInstance(self.assertJson(self.client.post("/upload", data={}), 422)["detail"], list)

    def test_unknown_response_mode_keeps_json(self):
        self.service.review_task.side_effect = ValueError("bad input")
        self.assertJson(self.client.post(ACCEPT, data={"response_mode": "json"}), 400)

    def test_json_body_keeps_json(self):
        self.service.review_task.side_effect = ValueError("bad input")
        self.assertJson(self.client.post(ACCEPT, json={"response_mode": "html"}), 400)

    def test_html_route_errors_render_a_page(self):
        self.service.get_task.side_effect = TaskNotFoundError("task_1")
        self.service.get_task_observability.side_effect = TaskNotFoundError("task_1")
        self.service.get_task_logs.side_effect = TaskNotFoundError("task_1")
        self.assertBrowserPage(self.client.get("/tasks/demo/task_1/live"), 404, "Bulunamadı")

    def test_unsafe_task_id_gets_no_task_link(self):
        self.service.review_task.side_effect = ValueError("bad input")
        page = self.client.post('/tasks/demo/x"onmouseover=1/accept', data=HTML)
        self.assertBrowserPage(page, 400, "Geçersiz istek")
        self.assertNotIn("Görev satırına git", page.text)

    def test_unknown_route_keeps_json_404(self):
        self.assertJson(self.client.get("/no-such-page"), 404)


class RedactionGapTests(unittest.TestCase):
    def redact(self, value, max_chars=4000):
        return ConservativeContextRedactor().redact_text(value, max_chars=max_chars)

    def test_secrets_are_redacted(self):
        bot = "123456789:AAHabcdefghijklmnopqrstuvwxyz1234567"
        cases = {
            f"bot token {bot} used": "bot token [REDACTED] used",
            f"GET https://api.telegram.org/bot{bot}/getMe": "GET https://api.telegram.org/bot[REDACTED]/getMe",
            "Authorization: Basic dXNlcjpwYXNzd29yZA==": "Authorization: Basic [REDACTED]",
            "proxy-authorization: Digest abcdef": "proxy-authorization: Digest [REDACTED]",
            '{"Authorization": "Token abc123"}': '{"Authorization": "Token [REDACTED]"}',
            "Authorization: rawvalue": "Authorization: [REDACTED]",
            '{"password": "correct horse battery", "user": "bob"}': '{"password=[REDACTED]", "user": "bob"}',
            "secret='two words' end": "secret=[REDACTED]' end",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(self.redact(value), expected)

    def test_private_key_blocks_are_redacted(self):
        cases = {
            "a\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3Bl\nbnNz\n-----END OPENSSH PRIVATE KEY-----\nz":
                "a\n[REDACTED PRIVATE KEY]\nz",
            "a\n-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIB": "a\n[REDACTED PRIVATE KEY]",
            "MIIEpAIB\nAAKCAQEA\n-----END PRIVATE KEY-----\nnext": "[REDACTED PRIVATE KEY]\nnext",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(self.redact(value), expected)

    def test_block_cut_by_the_length_bound_is_redacted(self):
        value = "-----BEGIN EC PRIVATE KEY-----\n" + "A" * 500 + "\n-----END EC PRIVATE KEY-----"
        self.assertEqual(self.redact(value, max_chars=100), "[REDACTED PRIVATE KEY]")

    def test_ordinary_text_stays_readable(self):
        for value in (
            "input_tokens=123 output_tokens=45",
            "basic functionality works fine",
            "authorization flow documented",
            "at 2026-11-15T12:34:56 elapsed 12345678:12",
            "-----BEGIN PUBLIC KEY-----\nMFkw\n-----END PUBLIC KEY-----",
            "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----",
        ):
            with self.subTest(value=value):
                self.assertEqual(self.redact(value), value)


if __name__ == "__main__":
    unittest.main()
