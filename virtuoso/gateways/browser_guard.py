"""Cross-site and DNS-rebinding guard for the loopback TCP Web API.

A browser can only reach the Web UI over TCP, where requests carry no kernel
peer credentials. Without this guard any web page the operator visits could
submit forms to ``http://127.0.0.1:<port>`` (CSRF), and a rebound DNS name
could read responses. The guard therefore:

- admits only requests whose ``Host`` names a trusted host (loopback names,
  the configured bind host, and hosts passed explicitly by the caller);
- rejects state-changing requests and WebSocket handshakes that a browser
  marks as cross-site (``Sec-Fetch-Site``) or whose ``Origin``/``Referer``
  differs from the requested host.

Requests without ``Origin``, ``Referer`` and ``Sec-Fetch-Site`` (curl, the
Telegram gateway, scripts) keep their existing behaviour. Requests that arrived
over the peer-checked Unix socket are already authenticated and pass through.
"""

from __future__ import annotations

import json
import logging
from typing import FrozenSet, Iterable, Optional, Tuple
from urllib.parse import urlsplit

from virtuoso.gateways.peer_gate import PEER_SCOPE_KEY

LOGGER = logging.getLogger("virtuoso.web.browser_guard")

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SAME_SITE_FETCH = frozenset({"same-origin", "none"})
GUARDED_HEADERS = frozenset({"host", "origin", "referer", "sec-fetch-site"})


def _hostname(netloc: str) -> Optional[str]:
    """Lower-case host of ``host[:port]`` or ``[v6][:port]``; None if malformed."""
    value = netloc.strip().lower()
    if not value:
        return None
    if value.startswith("["):
        end = value.find("]")
        if end <= 1:
            return None
        rest = value[end + 1:]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return None
        return value[1:end]
    host, sep, port = value.rpartition(":")
    if not sep:
        return value
    if not port.isdigit() or not host or ":" in host:
        return None
    return host


def _origin(value: str) -> Optional[str]:
    """``scheme://netloc`` of an http(s) Origin/Referer value; None otherwise."""
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.netloc or "@" in parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}".lower()


def _request_origin(scope, host_header: str) -> str:
    scheme = str(scope.get("scheme") or "http").lower()
    scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
    return f"{scheme}://{host_header.strip()}".lower()


class BrowserOriginGuardMiddleware:
    """ASGI middleware rejecting foreign Host headers and cross-site writes."""

    def __init__(self, app, *, trusted_hosts: Iterable[str] = ()) -> None:
        hosts = set(LOOPBACK_HOSTS)
        for host in trusted_hosts:
            name = str(host).strip().lower().strip("[]")
            if name:
                hosts.add(name)
        self.app = app
        self.trusted_hosts: FrozenSet[str] = frozenset(hosts)

    def decide(self, scope) -> Tuple[Optional[int], str]:
        """(None, reason) to admit, or (HTTP status, reason) to reject."""
        if PEER_SCOPE_KEY in scope:
            return None, "peer-authenticated"
        headers = {}
        for raw_name, raw_value in scope.get("headers") or ():
            name = raw_name.decode("latin-1").lower()
            if name not in GUARDED_HEADERS:
                continue
            if name in headers:
                return 400, f"duplicate {name} header"
            headers[name] = raw_value.decode("latin-1")
        host_header = headers.get("host", "")
        if _hostname(host_header) not in self.trusted_hosts:
            return 400, f"untrusted host {host_header[:100]!r}"
        is_write = scope["type"] == "websocket" or scope.get("method", "GET") not in SAFE_METHODS
        if not is_write:
            return None, "safe method"
        fetch_site = headers.get("sec-fetch-site")
        if fetch_site is not None and fetch_site.strip().lower() not in SAME_SITE_FETCH:
            return 403, f"sec-fetch-site={fetch_site[:40]!r}"
        expected = _request_origin(scope, host_header)
        for name in ("origin", "referer"):
            if name in headers:
                if _origin(headers[name]) != expected:
                    return 403, f"{name} {headers[name][:100]!r} does not match host"
                return None, f"same-origin {name}"
        return None, "no browser origin headers"

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        status, reason = self.decide(scope)
        if status is None:
            await self.app(scope, receive, send)
            return
        LOGGER.warning(
            "Rejected browser request %s %s (%s): %s",
            scope.get("method", "WEBSOCKET"), scope.get("path", ""), status, reason,
        )
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        detail = "Geçersiz Host başlığı." if status == 400 else "Siteler arası istek reddedildi."
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json")],
        })
        await send({
            "type": "http.response.body",
            "body": json.dumps({"detail": detail}).encode(),
        })
