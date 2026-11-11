#!/usr/bin/env python3
"""Fail-closed user-space AF_UNIX HTTP CONNECT allowlist egress proxy (V2).

Features:
  - Host-side AF_UNIX HTTP CONNECT server permitting only exact host:port targets
    in DEFAULT_ALLOWLIST (no wildcards).
  - Unbuffered socket head reading so pipelined CONNECT + TLS ClientHello bytes
    sent in a single write are preserved and forwarded upstream without deadlock.
  - Sandbox-side loopback TCP -> AF_UNIX bridge (`--bridge-unix <sock> -- <cmd>`)
    exposing HTTPS_PROXY/HTTP_PROXY on 127.0.0.1:<port> inside `bwrap --unshare-net`.
  - `--self-test` for local offline verification without external network calls.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import select
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
from typing import FrozenSet, Optional, Sequence, Tuple


DEFAULT_ALLOWLIST: FrozenSet[str] = frozenset(
    {
        "api.openai.com:443",
        "chatgpt.com:443",
        "api.anthropic.com:443",
        "claude.ai:443",
    }
)

MAX_HTTP_HEAD_BYTES = 16384


def parse_connect_target(raw_target: str) -> Optional[str]:
    target = raw_target.strip()
    if not target or ":" not in target or "/" in target or "*" in target:
        return None
    host, _, port_str = target.rpartition(":")
    host = host.strip().lower()
    if not host or not port_str.isdigit():
        return None
    port = int(port_str)
    if port <= 0 or port > 65535:
        return None
    return f"{host}:{port}"


def is_target_allowed(raw_target: str, allowlist: FrozenSet[str]) -> Tuple[bool, Optional[str]]:
    normalized = parse_connect_target(raw_target)
    if normalized is None:
        return False, None
    return normalized in allowlist, normalized


def _read_http_head(sock: socket.socket, max_bytes: int = MAX_HTTP_HEAD_BYTES) -> Tuple[bytes, bytes, bool]:
    """Read HTTP request head directly from raw socket without BufferedReader over-read.

    Returns (head_bytes, leftover_bytes, complete).
    """
    buf = bytearray()
    while len(buf) < max_bytes:
        chunk = sock.recv(4096)
        if not chunk:
            return bytes(buf), b"", False
        buf.extend(chunk)
        idx = buf.find(b"\r\n\r\n")
        if idx != -1:
            return bytes(buf[: idx + 4]), bytes(buf[idx + 4 :]), True
        idx_lf = buf.find(b"\n\n")
        if idx_lf != -1:
            return bytes(buf[: idx_lf + 2]), bytes(buf[idx_lf + 2 :]), True
    return bytes(buf), b"", False


def _relay_sockets(client: socket.socket, upstream: socket.socket) -> None:
    sockets = [client, upstream]
    while True:
        readable, _, exceptional = select.select(sockets, [], sockets, 30.0)
        if exceptional or not readable:
            break
        for sock in readable:
            other = upstream if sock is client else client
            data = sock.recv(16384)
            if not data:
                return
            other.sendall(data)


class _UnixThreadingServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(
        self,
        socket_path: str,
        handler_cls: type[socketserver.BaseRequestHandler],
        allowlist: FrozenSet[str],
    ) -> None:
        self.allowlist = allowlist
        super().__init__(socket_path, handler_cls)


class AllowlistProxyHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        client: socket.socket = self.request
        try:
            head, leftover, complete = _read_http_head(client)
            if not head:
                return
            if not complete:
                self._send_error(400, "Bad Request: incomplete or oversized HTTP header")
                return
            lines = head.decode("latin-1", errors="replace").splitlines()
            if not lines:
                self._send_error(400, "Bad Request")
                return
            parts = lines[0].strip().split()
            if len(parts) < 2:
                self._send_error(400, "Bad Request")
                return
            method, target = parts[0].upper(), parts[1]
            if method != "CONNECT":
                self._send_error(403, "Forbidden: only CONNECT is permitted")
                return
            allowed, normalized = is_target_allowed(target, self.server.allowlist)  # type: ignore[attr-defined]
            if not allowed or normalized is None:
                self._send_error(403, f"Forbidden: target not allowlisted ({target})")
                return
            host, _, port_str = normalized.rpartition(":")
            try:
                upstream = socket.create_connection((host, int(port_str)), timeout=10.0)
            except OSError as exc:
                self._send_error(502, f"Bad Gateway: {exc}")
                return
            try:
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if leftover:
                    upstream.sendall(leftover)
                _relay_sockets(client, upstream)
            finally:
                upstream.close()
        except OSError:
            return

    def _send_error(self, code: int, message: str) -> None:
        body = (message + "\n").encode("utf-8")
        resp = (
            f"HTTP/1.1 {code} {message}\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii", errors="replace") + body
        self.request.sendall(resp)


class _LoopbackBridgeHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        unix_sock_path: str = self.server.unix_sock_path  # type: ignore[attr-defined]
        client: socket.socket = self.request
        try:
            upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            upstream.connect(unix_sock_path)
        except OSError:
            return
        try:
            _relay_sockets(client, upstream)
        except OSError:
            return
        finally:
            upstream.close()


class _LoopbackBridgeServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, unix_sock_path: str) -> None:
        self.unix_sock_path = unix_sock_path
        super().__init__(("127.0.0.1", 0), _LoopbackBridgeHandler)


def run_bridge_exec(unix_sock_path: Path, command: Sequence[str]) -> int:
    """Expose AF_UNIX proxy on 127.0.0.1:<port> inside sandbox and exec command with HTTPS_PROXY."""
    if not unix_sock_path.exists():
        print(f"BLOCKED_EGRESS_NOT_WIRED: missing egress socket {unix_sock_path}", file=sys.stderr)
        return 126
    bridge = _LoopbackBridgeServer(str(unix_sock_path))
    port = int(bridge.server_address[1])
    bridge_thread = threading.Thread(target=bridge.serve_forever, daemon=True)
    bridge_thread.start()
    proxy_url = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env["HTTPS_PROXY"] = proxy_url
    env["HTTP_PROXY"] = proxy_url
    env["https_proxy"] = proxy_url
    env["http_proxy"] = proxy_url
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"

    child: Optional[subprocess.Popen[bytes]] = None

    def _forward_signal(signum: int, _frame: object) -> None:
        if child is not None and child.poll() is None:
            child.send_signal(signum)

    prev_term = signal.signal(signal.SIGTERM, _forward_signal)
    prev_int = signal.signal(signal.SIGINT, _forward_signal)
    try:
        child = subprocess.Popen(list(command), env=env)
        return int(child.wait())
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)
        bridge.shutdown()
        bridge.server_close()
        bridge_thread.join(timeout=2.0)


def run_self_test() -> dict[str, object]:
    """Verify 403 negative controls, pipelined CONNECT+TLS bytes, and loopback-to-AF_UNIX bridge."""
    with tempfile.TemporaryDirectory(prefix="virtuoso-proxy-selftest-") as tmp:
        sock_path = os.path.join(tmp, "egress.sock")

        echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        echo_srv.bind(("127.0.0.1", 0))
        echo_srv.listen(8)
        echo_port = int(echo_srv.getsockname()[1])
        stop_echo = threading.Event()

        def _echo_loop() -> None:
            echo_srv.settimeout(0.2)
            while not stop_echo.is_set():
                try:
                    conn, _ = echo_srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    data = conn.recv(4096)
                    if data:
                        conn.sendall(b"ECHO:" + data)

        echo_thread = threading.Thread(target=_echo_loop, daemon=True)
        echo_thread.start()

        allowlist = DEFAULT_ALLOWLIST | {f"127.0.0.1:{echo_port}"}
        proxy = _UnixThreadingServer(sock_path, AllowlistProxyHandler, allowlist=allowlist)
        proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        proxy_thread.start()

        bridge = _LoopbackBridgeServer(sock_path)
        bridge_port = int(bridge.server_address[1])
        bridge_thread = threading.Thread(target=bridge.serve_forever, daemon=True)
        bridge_thread.start()

        try:
            def _connect_via_unix(req: bytes) -> bytes:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                    cli.settimeout(3.0)
                    cli.connect(sock_path)
                    cli.sendall(req)
                    return cli.recv(4096)

            def _recv_until(sock: socket.socket, marker: bytes) -> bytes:
                buf = bytearray()
                while marker not in buf:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
                return bytes(buf)

            # Negative control 1: unauthorized domain -> 403
            r1 = _connect_via_unix(
                b"CONNECT unauthorized-domain.invalid:443 HTTP/1.1\r\nHost: unauthorized-domain.invalid:443\r\n\r\n"
            )
            assert b"403 Forbidden" in r1, f"Expected 403, got {r1!r}"

            # Negative control 2: raw DNS IP -> 403
            r2 = _connect_via_unix(b"CONNECT 8.8.8.8:53 HTTP/1.1\r\nHost: 8.8.8.8:53\r\n\r\n")
            assert b"403 Forbidden" in r2, f"Expected 403, got {r2!r}"

            # Negative control 3: wildcard -> 403
            r3 = _connect_via_unix(b"CONNECT *.openai.com:443 HTTP/1.1\r\nHost: *.openai.com:443\r\n\r\n")
            assert b"403 Forbidden" in r3, f"Expected 403, got {r3!r}"

            # Negative control 4: non-CONNECT GET -> 403
            r4 = _connect_via_unix(b"GET http://api.openai.com/ HTTP/1.1\r\nHost: api.openai.com\r\n\r\n")
            assert b"403 Forbidden" in r4, f"Expected 403, got {r4!r}"

            # Positive local AF_UNIX tunnel (sequential)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                cli.settimeout(3.0)
                cli.connect(sock_path)
                cli.sendall(
                    f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode("ascii")
                )
                head = _recv_until(cli, b"\r\n\r\n")
                assert head.startswith(b"HTTP/1.1 200"), f"Tunnel failed: {head!r}"
                cli.sendall(b"ping-v2")
                echoed = cli.recv(4096)
                assert echoed == b"ECHO:ping-v2", f"Unexpected echo: {echoed!r}"

            # Regression test (HIGH-4): pipelined CONNECT + TLS ClientHello bytes in single write
            pipelined_tls = b"\x16\x03\x01\x00\x0apipelined-tls"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                cli.settimeout(3.0)
                cli.connect(sock_path)
                cli.sendall(
                    f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode("ascii")
                    + pipelined_tls
                )
                resp = _recv_until(cli, b"ECHO:" + pipelined_tls)
                assert resp.startswith(b"HTTP/1.1 200 Connection Established\r\n\r\n"), f"Bad head: {resp!r}"
                assert resp.endswith(b"ECHO:" + pipelined_tls), f"Pipelined bytes lost: {resp!r}"

            # Regression test (HIGH-4): Loopback TCP bridge -> AF_UNIX proxy (including pipelined TLS)
            with socket.create_connection(("127.0.0.1", bridge_port), timeout=3.0) as cli:
                cli.settimeout(3.0)
                cli.sendall(
                    f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode("ascii")
                    + b"\x16\x03\x01bridge"
                )
                resp = _recv_until(cli, b"ECHO:\x16\x03\x01bridge")
                assert resp.startswith(b"HTTP/1.1 200 Connection Established\r\n\r\n"), f"Bridge failed: {resp!r}"
                assert resp.endswith(b"ECHO:\x16\x03\x01bridge"), f"Bridge lost pipelined bytes: {resp!r}"

            return {
                "self_test": True,
                "overall_status": "PASS",
                "default_allowlist": sorted(DEFAULT_ALLOWLIST),
                "checks": [
                    "reject_unauthorized_domain_403",
                    "reject_raw_ip_dns_403",
                    "reject_wildcard_403",
                    "reject_non_connect_403",
                    "local_af_unix_tunnel_echo",
                    "pipelined_connect_plus_tls_bytes",
                    "loopback_tcp_to_unix_bridge",
                ],
            }
        finally:
            stop_echo.set()
            bridge.shutdown()
            bridge.server_close()
            bridge_thread.join(timeout=2.0)
            proxy.shutdown()
            proxy.server_close()
            proxy_thread.join(timeout=2.0)
            echo_srv.close()
            echo_thread.join(timeout=2.0)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Fail-closed AF_UNIX allowlist CONNECT proxy")
    parser.add_argument("--socket", type=Path, help="AF_UNIX socket path to bind")
    parser.add_argument(
        "--allow",
        action="append",
        default=[],
        help="Additional exact host:port target (no wildcards)",
    )
    parser.add_argument(
        "--bridge-unix",
        type=Path,
        default=None,
        help="Run inside sandbox: bind 127.0.0.1:0 -> AF_UNIX socket and exec command after --",
    )
    parser.add_argument("--self-test", action="store_true", help="Run offline proxy negative/positive tests")
    args, remainder = parser.parse_known_args(argv)

    if args.self_test:
        report = run_self_test()
        print(json.dumps(report, indent=2))
        return 0

    if args.bridge_unix is not None:
        cmd = list(remainder)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("--bridge-unix requires a command after --")
        return run_bridge_exec(args.bridge_unix, cmd)

    if remainder:
        parser.error(f"Unrecognized arguments: {remainder}")

    if args.socket is None:
        parser.error("--socket is required unless --self-test or --bridge-unix is passed")

    extra: set[str] = set()
    for item in args.allow:
        norm = parse_connect_target(item)
        if norm is None:
            print(f"BLOCKED: invalid allowlist target (wildcards forbidden): {item}", file=sys.stderr)
            return 2
        extra.add(norm)

    allowlist = DEFAULT_ALLOWLIST | frozenset(extra)
    sock_path = str(args.socket)
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    args.socket.parent.mkdir(parents=True, exist_ok=True)
    server = _UnixThreadingServer(sock_path, AllowlistProxyHandler, allowlist=allowlist)

    def _stop(_sig: int, _frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if os.path.exists(sock_path):
            os.unlink(sock_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
