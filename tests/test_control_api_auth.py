"""P0.1: the real Web control app rejects unauthenticated / non-operator callers
before any route handler (and therefore any CoordinationService call) runs.

Uses a mock CoordinationService: a rejected request must cause zero calls on it,
which is a strict superset of "no mutation". Does not use web_legacy_fixture.
"""

import dataclasses
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from test_web_peer_gate import RunningGate
from virtuoso.configuration import Settings
from virtuoso.gateways.peer_gate import ControlAPIAuthMiddleware
from virtuoso.gateways.web import create_app

HIGH_IMPACT = (
    ("accept", "/tasks/demo/task_1/accept"),
    ("delegation decision", "/tasks/demo/task_1/delegations/del_1/approve"),
    ("publish", "/publishes/demo/task_1/pub_1/publish"),
    ("remote push", "/remote/demo/deliveries/dlv_1/push"),
    ("policy activate", "/projects/demo/policy/pol_1/activate"),
    ("task submit", "/tasks"),
)
SPOOFED_HEADERS = {
    "X-User": "operator",
    "X-Principal": "operator:pilot",
    "X-Virtuoso-Principal": "operator:pilot",
    "X-Forwarded-For": "127.0.0.1",
    "X-Real-IP": "127.0.0.1",
    "X-Peer-Uid": str(os.geteuid()),
    "Authorization": "Bearer operator",
}


def _settings(**changes):
    base = Settings.from_environment({
        "VIRTUOSO_REPOSITORY_ROOT": "/tmp/virtuoso-control-api-auth",
        "VIRTUOSO_PROJECTS_ROOT": "/tmp/virtuoso-control-api-auth/p",
    })
    return dataclasses.replace(base, **changes)


def _service():
    service = mock.MagicMock(name="CoordinationService")
    service.can.return_value = True
    return service


class TcpWithoutIdentityProofTests(unittest.TestCase):
    """Default settings: TCP, legacy mode off -> every request is 401."""

    def setUp(self):
        self.service = _service()
        self.app = create_app(settings=_settings(), service=self.service)
        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.baseline = list(self.service.mock_calls)

    def test_mode_defaults_to_deny(self):
        self.assertEqual(self.app.state.control_api_mode, "deny")

    def test_high_impact_routes_are_401_with_no_service_call(self):
        for name, path in HIGH_IMPACT:
            with self.subTest(route=name), self.assertLogs("virtuoso.web.peer_gate", "WARNING"):
                response = self.client.post(path, data={"decision": "approve", "reason": "x"})
                self.assertEqual(response.status_code, 401)
                self.assertIn("PeerCred", response.headers.get("www-authenticate", ""))
        self.assertEqual(self.service.mock_calls, self.baseline)

    def test_spoofed_identity_headers_query_and_loopback_are_ignored(self):
        with self.assertLogs("virtuoso.web.peer_gate", "WARNING"):
            response = self.client.post(
                "/tasks/demo/task_1/accept?uid=%d&principal=operator:pilot" % os.geteuid(),
                headers=SPOOFED_HEADERS,
            )
            read = self.client.get("/", headers=SPOOFED_HEADERS)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(read.status_code, 401)
        self.assertEqual(self.service.mock_calls, self.baseline)

    def test_unix_mode_app_served_over_tcp_is_still_401(self):
        app = create_app(
            settings=_settings(web_bind="unix", web_allowed_peer_uids=(os.geteuid() + 1,)),
            service=self.service,
        )
        baseline = list(self.service.mock_calls)
        with self.assertLogs("virtuoso.web.peer_gate", "WARNING"):
            response = TestClient(app).post("/tasks/demo/task_1/accept", headers=SPOOFED_HEADERS)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.service.mock_calls, baseline)


class LegacyTcpModeTests(unittest.TestCase):
    def test_explicit_legacy_mode_restores_the_old_behaviour(self):
        service = _service()
        app = create_app(settings=_settings(web_legacy_tcp_principal=True), service=service)
        self.assertEqual(app.state.control_api_mode, "legacy_tcp")
        baseline = len(service.mock_calls)
        response = TestClient(app, raise_server_exceptions=False).post("/tasks/demo/task_1/accept")
        self.assertNotIn(response.status_code, (401, 403))
        self.assertGreater(len(service.mock_calls), baseline)


class RealUnixSocketTests(unittest.TestCase):
    """The real app behind the real peer-credential protocol and SO_PEERCRED."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        os.chmod(self.dir, 0o700)
        self.uid = os.geteuid()
        self.service = _service()

    def tearDown(self):
        self.tmp.cleanup()

    def _gate(self, operator_uid):
        app = create_app(
            settings=_settings(web_bind="unix", web_allowed_peer_uids=(operator_uid,)),
            service=self.service,
        )
        return RunningGate(self.dir, (), app=app)

    @staticmethod
    def _post(path, extra=b""):
        return (b"POST " + path.encode() + b" HTTP/1.1\r\nHost: localhost\r\n" + extra
                + b"Content-Length: 0\r\nConnection: close\r\n\r\n")

    def test_non_operator_uid_is_403_on_every_high_impact_route_with_no_service_call(self):
        spoof = b"".join(f"{k}: {v}\r\n".encode() for k, v in SPOOFED_HEADERS.items())
        with self._gate(self.uid + 1) as gate:
            baseline = list(self.service.mock_calls)
            with self.assertLogs("virtuoso.web.peer_gate", "WARNING"):
                for name, path in HIGH_IMPACT:
                    with self.subTest(route=name):
                        self.assertTrue(gate.raw(self._post(path, spoof)).startswith(b"HTTP/1.1 403"))
            self.assertEqual(self.service.mock_calls, baseline)

    def test_operator_uid_reaches_the_route(self):
        if self.uid == 0:
            self.skipTest("root is never an operator")
        with self._gate(self.uid) as gate:
            baseline = len(self.service.mock_calls)
            response = gate.raw(self._post("/tasks/demo/task_1/accept"))
            self.assertFalse(response.startswith(b"HTTP/1.1 401") or response.startswith(b"HTTP/1.1 403"))
            self.assertGreater(len(self.service.mock_calls), baseline)


class RootIsNeverAnOperatorTests(unittest.TestCase):
    def test_root_peer_is_403_even_if_the_set_were_bypassed(self):
        from virtuoso.gateways.peer_gate import PEER_SCOPE_KEY, PeerCredentials

        middleware = ControlAPIAuthMiddleware(mock.Mock(), mode="unix", operator_uids=(1001,))
        middleware.operator_uids = frozenset({0, 1001})  # simulate a corrupted set
        status, _ = middleware.decide({"type": "http", PEER_SCOPE_KEY: PeerCredentials(1, 0, 0)})
        self.assertEqual(status, 403)
        status, _ = middleware.decide({"type": "http", PEER_SCOPE_KEY: PeerCredentials(1, 1001, 1001)})
        self.assertIsNone(status)
        status, _ = middleware.decide({"type": "http", PEER_SCOPE_KEY: None})
        self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main()
