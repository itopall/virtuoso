"""P0b/P0.1: the Web control API on a Unix socket only serves kernel-proven operator UIDs."""

import dataclasses
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import uvicorn

import test_pilot_deployment as deployment
from virtuoso.configuration import ConfigurationError, Settings
from virtuoso.gateways.peer_gate import (
    ControlAPIAuthMiddleware,
    ControlSocketError,
    bind_control_socket,
    peer_credential_protocol,
    serve_unix,
)
from virtuoso.pilot_host_verification import _http_probe
from virtuoso.pilot_operations import run_host_preflight


class RecordingApp:
    """Minimal ASGI app that records every request it is asked to handle."""

    def __init__(self):
        self.requests = []

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        self.requests.append((scope["method"], scope["path"]))
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"ok"})


class RunningGate:
    def __init__(self, directory: Path, allowed, app=None):
        self.path = directory / "control.sock"
        self.app = RecordingApp()
        served = app or ControlAPIAuthMiddleware(self.app, mode="unix", operator_uids=allowed)
        self.listener = bind_control_socket(self.path)
        config = uvicorn.Config(
            served, fd=self.listener.fileno(), http=peer_credential_protocol(),
            ws="none", log_level="critical", proxy_headers=False,
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.02)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(10)
        self.listener.close()

    def raw(self, request: bytes) -> bytes:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            client.connect(str(self.path))
            try:
                client.sendall(request)
            except (BrokenPipeError, ConnectionResetError):
                return b""
            chunks = []
            while True:
                try:
                    chunk = client.recv(65536)
                except ConnectionResetError:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)


GET = b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
POST = (b"POST /tasks/demo/task_x/accept HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n"
        b"Connection: close\r\n\r\n")


class PeerGateServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        os.chmod(self.dir, 0o700)
        self.uid = os.geteuid()

    def tearDown(self):
        self.tmp.cleanup()

    def test_allowed_uid_gets_responses(self):
        with RunningGate(self.dir, {self.uid}) as gate:
            self.assertTrue(gate.raw(GET).startswith(b"HTTP/1.1 200"))
            self.assertTrue(gate.raw(POST).startswith(b"HTTP/1.1 200"))
            self.assertEqual(gate.app.requests, [("GET", "/"), ("POST", "/tasks/demo/task_x/accept")])

    def test_other_uid_gets_403_and_the_app_sees_nothing(self):
        # Real SO_PEERCRED: the kernel reports this process's UID, which is not
        # the configured operator, so this is a genuine "different UID" case
        # without creating a second account.
        with self.assertLogs("virtuoso.web.peer_gate", "WARNING") as logs, \
                RunningGate(self.dir, {self.uid + 1}) as gate:
            self.assertTrue(gate.raw(POST).startswith(b"HTTP/1.1 403"))
            self.assertTrue(gate.raw(GET).startswith(b"HTTP/1.1 403"))
            self.assertEqual(gate.app.requests, [])
        self.assertTrue(any(f"uid={self.uid} pid={os.getpid()}" in line for line in logs.output))

    def test_spoofed_identity_headers_and_query_do_not_help(self):
        spoof = (
            b"POST /tasks/demo/task_x/accept?uid=%d&principal=operator:pilot HTTP/1.1\r\n"
            b"Host: localhost\r\nX-User: operator\r\nX-Principal: operator:pilot\r\n"
            b"X-Virtuoso-Principal: operator:pilot\r\nX-Forwarded-For: 127.0.0.1\r\n"
            b"X-Real-IP: 127.0.0.1\r\nAuthorization: Bearer x\r\n"
            b"Content-Length: 0\r\nConnection: close\r\n\r\n"
        ) % (self.uid + 1)
        with self.assertLogs("virtuoso.web.peer_gate", "WARNING"), \
                RunningGate(self.dir, {self.uid + 1}) as gate:
            self.assertTrue(gate.raw(spoof).startswith(b"HTTP/1.1 403"))
            self.assertEqual(gate.app.requests, [])

    def test_unreadable_peer_credentials_is_401(self):
        with mock.patch("virtuoso.gateways.peer_gate.peer_credentials", side_effect=OSError("no creds")), \
                self.assertLogs("virtuoso.web.peer_gate", "WARNING"), \
                RunningGate(self.dir, {self.uid}) as gate:
            response = gate.raw(POST)
            self.assertTrue(response.startswith(b"HTTP/1.1 401"))
            self.assertIn(b"www-authenticate: peercred", response.lower())
            self.assertEqual(gate.app.requests, [])

    def test_legacy_mode_does_not_admit_a_non_operator_unix_peer(self):
        app = RecordingApp()
        with self.assertLogs("virtuoso.web.peer_gate", "WARNING"), \
                RunningGate(self.dir, (), app=ControlAPIAuthMiddleware(app, mode="legacy_tcp")) as gate:
            self.assertTrue(gate.raw(GET).startswith(b"HTTP/1.1 403"))
        self.assertEqual(app.requests, [])

    def test_host_verification_probe_speaks_http_over_the_socket(self):
        with RunningGate(self.dir, {self.uid}) as gate:
            self.assertEqual(_http_probe(f"http+unix://{gate.path}"), {"ok": True, "status": 200})
        with self.assertLogs("virtuoso.web.peer_gate", "WARNING"), RunningGate(self.dir, {self.uid + 1}) as gate:
            self.assertEqual(_http_probe(f"http+unix://{gate.path}"), {"ok": False, "status": 403})

    def test_empty_or_root_operator_set_is_refused(self):
        for uids in ((), (0,), (0, self.uid + 1)):
            with self.subTest(uids=uids), self.assertRaises(ControlSocketError):
                ControlAPIAuthMiddleware(RecordingApp(), mode="unix", operator_uids=uids)
        with self.assertRaises(ControlSocketError):
            ControlAPIAuthMiddleware(RecordingApp(), mode="open")


class ServeUnixTests(unittest.TestCase):
    def app(self, mode, uids):
        return mock.Mock(state=mock.Mock(control_api_mode=mode, control_api_operator_uids=uids))

    def test_refuses_an_app_without_unix_peer_authentication(self):
        for mode in ("legacy_tcp", "deny", None):
            with self.subTest(mode=mode), mock.patch("virtuoso.gateways.peer_gate.bind_control_socket") as bind, \
                    self.assertRaises(ControlSocketError):
                serve_unix(self.app(mode, (os.geteuid() + 1,)), Path("/run/v/c.sock"))
            bind.assert_not_called()

    def test_refuses_the_daemon_uid_as_operator_unless_opted_in(self):
        with mock.patch("virtuoso.gateways.peer_gate.bind_control_socket") as bind, \
                self.assertRaises(ControlSocketError):
            serve_unix(self.app("unix", (os.geteuid(),)), Path("/run/v/c.sock"))
        bind.assert_not_called()
        with mock.patch("virtuoso.gateways.peer_gate.bind_control_socket") as bind, \
                mock.patch("uvicorn.Server") as server, \
                self.assertLogs("virtuoso.web.peer_gate", "WARNING"):
            serve_unix(self.app("unix", (os.geteuid(),)), Path("/run/v/c.sock"), allow_daemon_uid=True)
        bind.assert_called_once()
        server.return_value.run.assert_called_once()


class BindControlSocketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        os.chmod(self.dir, 0o700)
        self.path = self.dir / "control.sock"

    def tearDown(self):
        self.tmp.cleanup()

    def test_mode_is_0660_whatever_the_umask(self):
        previous = os.umask(0)
        try:
            listener = bind_control_socket(self.path)
        finally:
            os.umask(previous)
        listener.close()
        metadata = os.lstat(self.path)
        self.assertTrue(stat.S_ISSOCK(metadata.st_mode))
        self.assertEqual(stat.S_IMODE(metadata.st_mode), 0o660)
        self.assertEqual(os.umask(previous), previous)

    def test_refuses_symlink_and_regular_file(self):
        target = self.dir / "target"
        target.write_text("keep")
        self.path.symlink_to(target)
        with self.assertRaises(ControlSocketError):
            bind_control_socket(self.path)
        self.path.unlink()
        self.path.write_text("keep")
        with self.assertRaises(ControlSocketError):
            bind_control_socket(self.path)
        self.assertEqual(target.read_text(), "keep")
        self.assertEqual(self.path.read_text(), "keep")

    def test_replaces_a_stale_socket_of_its_own(self):
        bind_control_socket(self.path).close()
        bind_control_socket(self.path).close()
        self.assertTrue(stat.S_ISSOCK(os.lstat(self.path).st_mode))

    def test_refuses_shared_writable_or_relative_location(self):
        os.chmod(self.dir, 0o777)
        with self.assertRaises(ControlSocketError):
            bind_control_socket(self.path)
        with self.assertRaises(ControlSocketError):
            bind_control_socket(Path("control.sock"))
        with self.assertRaises(ControlSocketError):
            bind_control_socket(self.dir / "missing" / "control.sock")


class SettingsTests(unittest.TestCase):
    base = {"VIRTUOSO_REPOSITORY_ROOT": "/tmp/virtuoso-settings-test", "VIRTUOSO_PROJECTS_ROOT": "/tmp/virtuoso-settings-test/p"}

    def settings(self, **extra):
        return Settings.from_environment({**self.base, **extra})

    def test_default_is_tcp(self):
        settings = self.settings()
        self.assertEqual(settings.web_bind, "tcp")
        self.assertEqual(settings.web_allowed_peer_uids, ())
        self.assertFalse(settings.web_legacy_tcp_principal)
        self.assertEqual(settings.control_api_auth_mode, "deny")

    def test_legacy_tcp_is_explicit_opt_in(self):
        settings = self.settings(VIRTUOSO_WEB_LEGACY_TCP_PRINCIPAL="true")
        self.assertEqual(settings.control_api_auth_mode, "legacy_tcp")
        self.assertEqual(settings.sanitized_summary()["web_auth_mode"], "legacy_tcp")

    def test_unix_mode_from_environment(self):
        settings = self.settings(
            VIRTUOSO_WEB_BIND="unix", VIRTUOSO_WEB_SOCKET="/run/v/c.sock", VIRTUOSO_WEB_ALLOWED_UIDS="1001, 1001,1002",
        )
        self.assertEqual(settings.web_socket_path, Path("/run/v/c.sock"))
        self.assertEqual(settings.web_allowed_peer_uids, (1001, 1002))
        self.assertEqual(settings.sanitized_summary()["web_bind"], "unix")
        self.assertEqual(settings.control_api_auth_mode, "unix")

    def test_invalid_settings_fail_closed(self):
        for extra in (
            {"VIRTUOSO_WEB_BIND": "udp"},
            {"VIRTUOSO_WEB_BIND": "unix"},
            {"VIRTUOSO_WEB_BIND": "unix", "VIRTUOSO_WEB_ALLOWED_UIDS": "operator"},
            {"VIRTUOSO_WEB_BIND": "unix", "VIRTUOSO_WEB_ALLOWED_UIDS": "-1"},
            {"VIRTUOSO_WEB_BIND": "unix", "VIRTUOSO_WEB_ALLOWED_UIDS": "1001", "VIRTUOSO_WEB_SOCKET": "rel.sock"},
            {"VIRTUOSO_WEB_ALLOWED_UIDS": "1001"},
            {"VIRTUOSO_WEB_BIND": "unix", "VIRTUOSO_WEB_ALLOWED_UIDS": "0"},
            {"VIRTUOSO_WEB_BIND": "unix", "VIRTUOSO_WEB_ALLOWED_UIDS": "1001,0"},
            {"VIRTUOSO_WEB_BIND": "unix", "VIRTUOSO_WEB_ALLOWED_UIDS": "1001",
             "VIRTUOSO_WEB_LEGACY_TCP_PRINCIPAL": "true"},
            {"VIRTUOSO_WEB_ALLOW_DAEMON_UID_OPERATOR": "true"},
            {"VIRTUOSO_WEB_LEGACY_TCP_PRINCIPAL": "maybe"},
        ):
            with self.subTest(extra=extra), self.assertRaises(ConfigurationError):
                self.settings(**extra)


class ServerEntrypointTests(unittest.TestCase):
    def test_unix_mode_never_opens_tcp(self):
        import server

        settings = SettingsTests().settings(
            VIRTUOSO_WEB_BIND="unix", VIRTUOSO_WEB_SOCKET="/run/v/c.sock", VIRTUOSO_WEB_ALLOWED_UIDS="1001",
        )
        with mock.patch.object(server.Settings, "from_environment", return_value=settings), \
                mock.patch("virtuoso.gateways.peer_gate.serve_unix") as serve_unix, \
                mock.patch("uvicorn.run") as tcp_run:
            server.main()
        tcp_run.assert_not_called()
        serve_unix.assert_called_once_with(server.app, Path("/run/v/c.sock"), allow_daemon_uid=False)

    def test_tcp_without_identity_proof_refuses_to_start(self):
        import server

        settings = SettingsTests().settings()
        with mock.patch.object(server.Settings, "from_environment", return_value=settings), \
                mock.patch("virtuoso.gateways.peer_gate.serve_unix") as serve_unix, \
                mock.patch("uvicorn.run") as tcp_run, self.assertRaises(SystemExit):
            server.main()
        serve_unix.assert_not_called()
        tcp_run.assert_not_called()

    def test_legacy_tcp_mode_runs_only_when_opted_in(self):
        import server

        settings = SettingsTests().settings(VIRTUOSO_WEB_LEGACY_TCP_PRINCIPAL="true")
        with self.assertLogs("virtuoso.web", "WARNING"), \
                mock.patch.object(server.Settings, "from_environment", return_value=settings), \
                mock.patch("virtuoso.gateways.peer_gate.serve_unix") as serve_unix, \
                mock.patch("uvicorn.run") as tcp_run:
            server.main()
        serve_unix.assert_not_called()
        tcp_run.assert_called_once_with(server.app, host="127.0.0.1", port=8000)


class HostPreflightTests(unittest.TestCase):
    setUp = deployment.PilotDeploymentTests.setUp
    tearDown = deployment.PilotDeploymentTests.tearDown
    _settings = deployment.PilotDeploymentTests._settings

    def test_unix_mode_reports_socket_and_never_binds_tcp(self):
        settings = dataclasses.replace(self._settings(), web_bind="unix", web_allowed_peer_uids=(os.geteuid(),))
        with mock.patch("virtuoso.pilot_operations.socket.socket") as socket_type:
            report = run_host_preflight(settings, minimum_free_gb=0, hard_fail_free_gb=0, probe_web_port=True)
        socket_type.assert_not_called()
        checks = [item for item in report.checks if item.name == "web_bind_port"]
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0].details["bind"], "unix")


if __name__ == "__main__":
    unittest.main()
