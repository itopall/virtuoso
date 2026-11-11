#!/usr/bin/env python3
"""Fail-closed user-space AF_UNIX HTTP CONNECT allowlist egress proxy (V2).

Only exact host:port targets in DEFAULT_ALLOWLIST (no wildcards) are permitted.
Supports --self-test for local loopback verification without external network calls.
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import select
import signal
import socket
import socketserver
import sys
import tempfile
import threading
from typing import FrozenSet, Iterable, Optional, Tuple


DEFAULT_ALLOWLIST: FrozenSet[str] = frozenset(
    {
        "api.openai.com:443",
        "chatgpt.com:443",
        "api.anthropic.com:443",
        "claude.ai:443",
    }
)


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


class AllowlistProxyHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            request_line = self.rfile.readline(8192).decode("latin-1", errors="replace").strip()
            if not request_line:
                return
            parts = request_line.split()
            if len(parts) < 2:
                self._send_error(400, "Bad Request")
                return
            method, target = parts[0].upper(), parts[1]
            # Drain remaining headers up to blank line
            for _ in range(128):
                line = self.rfile.readline(8192)
                if not line or line in (b"\r\n", b"\n"):
                    break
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
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self.wfile.flush()
                self._relay(self.connection, upstream)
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
        self.wfile.write(resp)
        self.wfile.flush()

    @staticmethod
    def _relay(client: socket.socket, upstream: socket.socket) -> None:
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


def run_self_test() -> dict[str, object]:
    """Verify 403 negative controls and local AF_UNIX tunnel with zero external network calls."""
    with tempfile.TemporaryDirectory(prefix="virtuoso-proxy-selftest-") as tmp:
        sock_path = os.path.join(tmp, "egress.sock")

        # Start local loopback echo fixture on 127.0.0.1:0
        echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        echo_srv.bind(("127.0.0.1", 0))
        echo_srv.listen(4)
        echo_port = int(echo_srv.getsockname()[1])

        def _echo_once() -> None:
            conn, _ = echo_srv.accept()
            with conn:
                data = conn.recv(1024)
                if data:
                    conn.sendall(b"ECHO:" + data)

        echo_thread = threading.Thread(target=_echo_once, daemon=True)
        echo_thread.start()

        allowlist = DEFAULT_ALLOWLIST | {f"127.0.0.1:{echo_port}"}
        proxy = _UnixThreadingServer(sock_path, AllowlistProxyHandler, allowlist=allowlist)
        proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        proxy_thread.start()

        try:
            def _connect_via_unix(req: bytes) -> bytes:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                    cli.settimeout(3.0)
                    cli.connect(sock_path)
                    cli.sendall(req)
                    return cli.recv(4096)

            # Negative control 1: unauthorized domain -> 403
            r1 = _connect_via_unix(b"CONNECT unauthorized-domain.invalid:443 HTTP/1.1\r\nHost: unauthorized-domain.invalid:443\r\n\r\n")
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

            # Positive local loopback fixture tunnel
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                cli.settimeout(3.0)
                cli.connect(sock_path)
                cli.sendall(
                    f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode("ascii")
                )
                head = cli.recv(4096)
                assert head.startswith(b"HTTP/1.1 200"), f"Tunnel failed: {head!r}"
                cli.sendall(b"ping-v2")
                echoed = cli.recv(4096)
                assert echoed == b"ECHO:ping-v2", f"Unexpected echo: {echoed!r}"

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
                ],
            }
        finally:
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
    parser.add_argument("--self-test", action="store_true", help="Run offline proxy negative/positive tests")
    args = parser.parse_args(argv)

    if args.self_test:
        report = run_self_test()
        print(json.dumps(report, indent=2))
        return 0

    if args.socket is None:
        parser.error("--socket is required unless --self-test is passed")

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
