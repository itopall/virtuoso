"""V1 Task 1: the TCP Web API rejects cross-site writes and foreign Host headers.

A browser reaches the Web UI only over TCP (legacy mode, no identity proof), so
any page the operator visits could otherwise POST forms to the loopback API
(CSRF) or read it through a rebound DNS name. Uses a mock CoordinationService:
a rejected request must cause zero calls on it.
"""

import dataclasses
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from virtuoso.configuration import Settings
from virtuoso.gateways.browser_guard import BrowserOriginGuardMiddleware, _hostname
from virtuoso.gateways.peer_gate import PEER_SCOPE_KEY
from virtuoso.gateways.web import create_app

BASE = "http://127.0.0.1:8000"
HIGH_IMPACT = (
    "/tasks/demo/task_1/accept",
    "/publishes/demo/task_1/pub_1/authorize",
    "/publishes/demo/task_1/pub_1/publish",
    "/remote/demo/deliveries/dlv_1/push",
    "/upload",
)


def _settings(**changes):
    base = Settings.from_environment({
        "VIRTUOSO_REPOSITORY_ROOT": "/tmp/virtuoso-browser-guard",
        "VIRTUOSO_PROJECTS_ROOT": "/tmp/virtuoso-browser-guard/p",
        "VIRTUOSO_WEB_LEGACY_TCP_PRINCIPAL": "true",
    })
    return dataclasses.replace(base, **changes)


class LegacyTcpBrowserGuardTests(unittest.TestCase):
    def setUp(self):
        self.service = mock.MagicMock(name="CoordinationService")
        self.service.can.return_value = True
        app = create_app(settings=_settings(), service=self.service)
        self.assertEqual(app.state.control_api_mode, "legacy_tcp")
        self.client = TestClient(
            app, base_url=BASE, raise_server_exceptions=False, follow_redirects=False,
        )
        self.service.reset_mock()

    def assertRejected(self, response, status):
        self.assertEqual(response.status_code, status, response.text[:200])
        self.assertEqual(self.service.mock_calls, [])
        self.service.reset_mock()

    def assertAdmitted(self, response):
        self.assertNotIn(response.status_code, (400, 401, 403), response.text[:200])
        self.assertNotEqual(self.service.mock_calls, [])
        self.service.reset_mock()

    def test_cross_site_form_posts_are_rejected_before_any_service_call(self):
        for path in HIGH_IMPACT:
            for headers in (
                {"Origin": "http://evil.example"},
                {"Origin": "null"},
                {"Origin": "http://127.0.0.1:9999"},
                {"Origin": "https://127.0.0.1:8000"},
                {"Referer": "http://evil.example/page"},
                {"Sec-Fetch-Site": "cross-site"},
                {"Sec-Fetch-Site": "same-site", "Origin": BASE},
            ):
                with self.subTest(path=path, headers=headers):
                    self.assertRejected(
                        self.client.post(path, data={"response_mode": "html"}, headers=headers),
                        403,
                    )

    def test_same_origin_browser_post_is_admitted(self):
        response = self.client.post(
            "/tasks/demo/task_1/accept",
            data={"response_mode": "html"},
            headers={"Origin": BASE, "Sec-Fetch-Site": "same-origin"},
        )
        self.assertAdmitted(response)

    def test_same_origin_referer_without_origin_is_admitted(self):
        response = self.client.post(
            "/tasks/demo/task_1/accept", headers={"Referer": BASE + "/#task-task_1"},
        )
        self.assertAdmitted(response)

    def test_non_browser_clients_without_origin_headers_are_unchanged(self):
        self.assertAdmitted(self.client.post("/tasks/demo/task_1/accept"))

    def test_foreign_host_is_rejected_even_for_reads(self):
        for host in ("evil.example", "evil.example:8000", "127.0.0.1.evil.example:8000", ""):
            with self.subTest(host=host):
                self.assertRejected(self.client.get("/", headers={"Host": host}), 400)

    def test_loopback_hosts_are_admitted_for_reads(self):
        for host in ("127.0.0.1:8000", "localhost:8000", "[::1]:8000", "LOCALHOST"):
            with self.subTest(host=host):
                response = self.client.get("/tasks/demo/task_1/logs", headers={"Host": host})
                self.assertNotIn(response.status_code, (400, 401, 403), response.text)

    def test_testserver_is_not_trusted_by_default(self):
        client = TestClient(self.client.app, raise_server_exceptions=False)
        self.assertRejected(client.get("/"), 400)


class GuardDecisionTests(unittest.TestCase):
    def setUp(self):
        self.guard = BrowserOriginGuardMiddleware(app=None)

    @staticmethod
    def scope(kind="http", method="POST", **headers):
        return {
            "type": kind,
            "method": method,
            "path": "/",
            "headers": [
                (name.replace("_", "-").encode(), value.encode())
                for name, value in headers.items()
            ],
        }

    def test_hostname_parsing(self):
        cases = {
            "127.0.0.1:8000": "127.0.0.1", "LocalHost": "localhost",
            "[::1]:8000": "::1", "[::1]": "::1", "": None, "127.0.0.1:x": None,
            "::1": None, "[::1]x": None,
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(_hostname(value), expected)

    def test_origin_scheme_must_match_request_scheme(self):
        same = self.guard.decide(self.scope(host="127.0.0.1:8000", origin="http://127.0.0.1:8000"))
        other = self.guard.decide(self.scope(host="127.0.0.1:8000", origin="https://127.0.0.1:8000"))
        self.assertIsNone(same[0])
        self.assertEqual(other[0], 403)

    def test_cross_site_websocket_handshake_is_rejected(self):
        status, _ = self.guard.decide(self.scope(
            "websocket", host="127.0.0.1:8000", origin="http://evil.example",
        ))
        self.assertEqual(status, 403)

    def test_duplicate_guarded_headers_are_rejected(self):
        scope = self.scope(host="127.0.0.1:8000")
        scope["headers"].append((b"host", b"evil.example"))
        self.assertEqual(self.guard.decide(scope)[0], 400)

    def test_unix_peer_requests_pass_through(self):
        scope = self.scope(host="anything", origin="http://evil.example")
        scope[PEER_SCOPE_KEY] = object()
        self.assertIsNone(self.guard.decide(scope)[0])

    def test_explicit_trusted_host_is_honoured(self):
        guard = BrowserOriginGuardMiddleware(app=None, trusted_hosts=("virtuoso.test",))
        self.assertIsNone(guard.decide(self.scope(method="GET", host="virtuoso.test:8000"))[0])


if __name__ == "__main__":
    unittest.main()
