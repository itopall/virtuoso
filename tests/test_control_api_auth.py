"""P0.1: the real Web control app rejects unauthenticated / non-operator callers
before any route handler (and therefore any CoordinationService call) runs.

Uses a mock CoordinationService: a rejected request must cause zero calls on it,
which is a strict superset of "no mutation". Does not use web_legacy_fixture.
"""

import asyncio
import dataclasses
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from test_web_peer_gate import RunningGate
from virtuoso.agents.registry import AgentRegistry
from virtuoso.bootstrap import bootstrap_authorization_policy, default_agent_config_path
from virtuoso.configuration import Settings
from virtuoso.core.authorization import AuthorizationService
from virtuoso.core.task_service import CoordinationService
from virtuoso.gateways.peer_gate import ControlAPIAuthMiddleware
from virtuoso.gateways.web import create_app

HIGH_IMPACT = (
    ("accept", "/tasks/demo/task_1/accept"),
    ("delegation decision", "/tasks/demo/task_1/delegations/del_1/approve"),
    ("publish", "/publishes/demo/task_1/pub_1/publish"),
    ("remote push", "/remote/demo/deliveries/dlv_1/push"),
    ("policy activate", "/projects/demo/policy/pol_1/activate"),
    ("task submit", "/upload"),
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
        client = TestClient(app, base_url="http://127.0.0.1:8000", raise_server_exceptions=False)
        response = client.post("/tasks/demo/task_1/accept")
        self.assertNotIn(response.status_code, (400, 401, 403))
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


def _store_digest(root: Path):
    digest = hashlib.sha256()
    count = 0
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        digest.update(str(path.relative_to(root)).encode() + b"\0" + path.read_bytes() + b"\0")
        count += 1
    return digest.hexdigest(), count


def _multipart_post(path, fields, extra=b""):
    boundary = "virtuosotestboundary"
    body = "".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'
        for key, value in fields.items()
    ).encode() + f"--{boundary}--\r\n".encode()
    return (
        f"POST {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
        f"Content-Type: multipart/form-data; boundary={boundary}\r\nContent-Length: {len(body)}\r\n"
    ).encode() + extra + b"\r\n" + body


class RealStoreNoMutationTests(unittest.TestCase):
    """A real CoordinationService and on-disk store, seeded with a queued task.

    Rejected requests must leave every byte of the store unchanged; the same
    submission from the operator UID must change it, so the check is not vacuous.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "state"
        self.root.mkdir()
        self.dir = base / "run"
        self.dir.mkdir(mode=0o700)
        self.uid = os.geteuid()
        self.service = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
            authorization=AuthorizationService(
                bootstrap_authorization_policy(web_principal_id="operator:local", telegram_user_id=0)
            ),
        )
        operator = self.service.authorization.resolve_principal("operator:local")
        seeded = self.service.submit_task(
            "seeded task", principal=operator, agent="codex", source="test"
        )
        self.project, self.task_id = seeded.project, seeded.task_id
        self.routes = (
            "/upload",
            f"/tasks/{self.project}/{self.task_id}/accept",
            f"/tasks/{self.project}/{self.task_id}/delegations/del_1/approve",
            f"/publishes/{self.project}/{self.task_id}/pub_1/publish",
            f"/remote/{self.project}/deliveries/dlv_1/push",
            f"/projects/{self.project}/policy/pol_1/activate",
        )
        self.fields = {"description": "intruder task", "agent": "codex", "decision": "approve"}

    def tearDown(self):
        self.tmp.cleanup()

    def _app(self, **changes):
        settings = Settings(
            repository_root=self.root, projects_root=self.root / "projects",
            agent_config=default_agent_config_path(), plugin_root=self.root / "plugins",
            web_principal="operator:local", **changes,
        )
        return create_app(settings=settings, service=self.service)

    def test_store_is_seeded(self):
        self.assertGreater(_store_digest(self.root)[1], 0)

    def test_non_operator_uid_changes_nothing_on_disk(self):
        spoof = b"".join(f"{k}: {v}\r\n".encode() for k, v in SPOOFED_HEADERS.items())
        app = self._app(web_bind="unix", web_allowed_peer_uids=(self.uid + 1,))
        before = _store_digest(self.root)
        with RunningGate(self.dir, (), app=app) as gate, \
                self.assertLogs("virtuoso.web.peer_gate", "WARNING"):
            for path in self.routes:
                with self.subTest(path=path):
                    response = gate.raw(_multipart_post(path, self.fields, spoof))
                    self.assertTrue(response.startswith(b"HTTP/1.1 403"), response[:40])
        self.assertEqual(_store_digest(self.root), before)

    def test_unauthenticated_tcp_changes_nothing_on_disk(self):
        client = TestClient(self._app(), raise_server_exceptions=False)
        before = _store_digest(self.root)
        with self.assertLogs("virtuoso.web.peer_gate", "WARNING"):
            for path in self.routes:
                with self.subTest(path=path):
                    response = client.post(path, data=self.fields, headers=SPOOFED_HEADERS)
                    self.assertEqual(response.status_code, 401)
        self.assertEqual(_store_digest(self.root), before)

    def test_operator_uid_submission_does_change_the_store(self):
        if self.uid == 0:
            self.skipTest("root is never an operator")
        app = self._app(web_bind="unix", web_allowed_peer_uids=(self.uid,))
        before = _store_digest(self.root)
        with RunningGate(self.dir, (), app=app) as gate:
            response = gate.raw(_multipart_post("/upload", self.fields))
        self.assertTrue(response.startswith(b"HTTP/1.1 200"), response[:200])
        self.assertNotEqual(_store_digest(self.root), before)


class WebSocketRejectionTests(unittest.TestCase):
    def _run(self, scope):
        inner = mock.AsyncMock()
        sent = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "websocket.connect"}

        middleware = ControlAPIAuthMiddleware(inner, mode="unix", operator_uids=(1001,))
        with self.assertLogs("virtuoso.web.peer_gate", "WARNING"):
            asyncio.run(middleware(scope, receive, send))
        return inner, sent

    def test_unauthenticated_and_non_operator_websockets_are_closed_1008(self):
        from virtuoso.gateways.peer_gate import PEER_SCOPE_KEY, PeerCredentials

        for scope in (
            {"type": "websocket", "path": "/ws"},
            {"type": "websocket", "path": "/ws", PEER_SCOPE_KEY: None},
            {"type": "websocket", "path": "/ws", PEER_SCOPE_KEY: PeerCredentials(1, 1002, 1002)},
            {"type": "websocket", "path": "/ws", PEER_SCOPE_KEY: PeerCredentials(1, 0, 0)},
        ):
            with self.subTest(scope=scope):
                inner, sent = self._run(scope)
                inner.assert_not_called()
                self.assertEqual(sent, [{"type": "websocket.close", "code": 1008}])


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
