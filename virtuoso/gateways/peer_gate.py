"""Control API authentication bound to the kernel's view of the connection.

Identity for the Web control API comes from one place: the SO_PEERCRED
credentials the kernel records for a Unix socket connection. The HTTP protocol
class reads them once, when the connection is accepted, and attaches them to
the ASGI scope of every request on that connection under a top-level key that
no client byte can reach (request headers live in ``scope["headers"]``).
``ControlAPIAuthMiddleware`` admits a request only when those credentials name
a configured operator UID:

* no kernel credentials (TCP, or the read failed): 401, unless the explicit,
  unauthenticated legacy TCP mode is on;
* credentials for any other UID, root included: 403;
* a rejected request never reaches a route handler, so it mutates nothing.

Headers, query parameters, the client address and anything else the client
says about itself are never treated as evidence of identity.

The socket file is created with mode 0660 regardless of umask. Its group is
left to the service manager (systemd RuntimeDirectory/SocketGroup); this module
never changes ownership.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import stat
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, FrozenSet, Iterable, Optional, Tuple

from uvicorn.protocols.http.h11_impl import H11Protocol

LOGGER = logging.getLogger("virtuoso.web.peer_gate")
SOCKET_MODE = 0o660
PEER_SCOPE_KEY = "virtuoso.peer_credentials"
MODE_UNIX = "unix"
MODE_LEGACY_TCP = "legacy_tcp"
MODE_DENY = "deny"
_MODES = frozenset({MODE_UNIX, MODE_LEGACY_TCP, MODE_DENY})
_UCRED = struct.Struct("3i")


class ControlSocketError(RuntimeError):
    pass


@dataclass(frozen=True)
class PeerCredentials:
    """What the kernel reported for the connecting process at connect() time."""

    pid: int
    uid: int
    gid: int


def peer_credentials(sock) -> tuple[int, int, int]:
    """(pid, uid, gid) of the process on the other end of a Unix socket."""
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _UCRED.size)
    return _UCRED.unpack(raw)


def _read_peer(transport) -> Optional[PeerCredentials]:
    try:
        sock = transport.get_extra_info("socket")
        if sock is None or sock.family != socket.AF_UNIX:
            return None
        pid, uid, gid = peer_credentials(sock)
    except OSError:
        return None
    if uid < 0:  # overflow/unknown UID as reported through a signed int
        return None
    return PeerCredentials(pid, uid, gid)


def peer_credential_protocol() -> type:
    """An H11Protocol subclass that binds each connection's SO_PEERCRED to its requests."""
    if not sys.platform.startswith("linux"):
        raise ControlSocketError("Peer credential checks require Linux SO_PEERCRED")

    class PeerCredentialH11Protocol(H11Protocol):
        def connection_made(self, transport) -> None:  # type: ignore[override]
            super().connection_made(transport)
            # Read once from this connection's own socket. ``None`` (not a Unix
            # socket, or the read failed) is still recorded, so the request is
            # treated as unauthenticated rather than as "no transport info".
            peer = _read_peer(transport)
            inner: Any = self.app

            async def app_with_peer(scope, receive, send) -> None:
                if scope["type"] in ("http", "websocket"):
                    scope = dict(scope)
                    scope[PEER_SCOPE_KEY] = peer
                await inner(scope, receive, send)

            self.app = app_with_peer

    return PeerCredentialH11Protocol


class ControlAPIAuthMiddleware:
    """ASGI middleware: only operator UIDs proven by the kernel may use the API."""

    def __init__(self, app, *, mode: str, operator_uids: Iterable[int] = ()) -> None:
        if mode not in _MODES:
            raise ControlSocketError(f"Unknown control API auth mode: {mode!r}")
        uids: FrozenSet[int] = frozenset(int(uid) for uid in operator_uids)
        if 0 in uids:
            raise ControlSocketError("Root (UID 0) is never accepted as a control API operator")
        if mode == MODE_UNIX and not uids:
            raise ControlSocketError("Unix control API mode requires at least one operator UID")
        self.app = app
        self.mode = mode
        self.operator_uids = uids

    def decide(self, scope) -> Tuple[Optional[int], str]:
        """(None, reason) to admit, or (HTTP status, reason) to reject."""
        if PEER_SCOPE_KEY in scope:
            peer = scope[PEER_SCOPE_KEY]
            if not isinstance(peer, PeerCredentials):
                return 401, "peer credentials unavailable"
            if peer.uid == 0 or peer.uid not in self.operator_uids:
                return 403, f"uid={peer.uid} pid={peer.pid} is not an operator"
            return None, f"uid={peer.uid}"
        if self.mode == MODE_LEGACY_TCP:
            return None, "legacy unauthenticated TCP"
        return 401, "no kernel peer credentials"

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        status, reason = self.decide(scope)
        if status is None:
            await self.app(scope, receive, send)
            return
        LOGGER.warning(
            "Rejected control API %s %s (%s): %s",
            scope.get("method", "WEBSOCKET"), scope.get("path", ""), status, reason,
        )
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        detail = "Kimlik doğrulanmadı." if status == 401 else "Bu işlem için yetkiniz yok."
        headers = [(b"content-type", b"application/json")]
        if status == 401:
            headers.append((b"www-authenticate", b'PeerCred realm="virtuoso-control"'))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": json.dumps({"detail": detail}).encode()})


def bind_control_socket(path: Path, *, backlog: int = 64) -> socket.socket:
    """Create a listening Unix socket at ``path`` with mode 0660.

    Refuses a parent directory that others can write to (they could swap the
    path), and refuses to replace anything at ``path`` except a stale socket
    owned by this UID.
    """
    path = Path(path)
    if not path.is_absolute():
        raise ControlSocketError("Control socket path must be absolute")
    parent = path.parent
    try:
        parent_meta = os.lstat(parent)
    except FileNotFoundError as error:
        raise ControlSocketError(f"Control socket directory does not exist: {parent}") from error
    if not stat.S_ISDIR(parent_meta.st_mode):
        raise ControlSocketError(f"Control socket directory is not a directory: {parent}")
    if parent_meta.st_uid not in {0, os.geteuid()} or parent_meta.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise ControlSocketError(f"Control socket directory is writable by others: {parent}")
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.geteuid():
            raise ControlSocketError(f"Refusing to replace non-socket or foreign file: {path}")
        os.unlink(path)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    previous = os.umask(0o777 & ~SOCKET_MODE)
    try:
        listener.bind(str(path))
    except OSError:
        listener.close()
        raise
    finally:
        os.umask(previous)
    created = os.lstat(path)
    if not stat.S_ISSOCK(created.st_mode) or stat.S_IMODE(created.st_mode) != SOCKET_MODE:
        listener.close()
        raise ControlSocketError(f"Control socket has unexpected type or mode: {path}")
    listener.listen(backlog)
    return listener


def serve_unix(app, path: Path, *, allow_daemon_uid: bool = False) -> None:
    """Run the ASGI app on a Unix socket whose peers are checked per request.

    Refuses an app that does not enforce Unix peer authentication, and refuses
    to treat this daemon's own UID as an operator unless explicitly allowed:
    agents run as the daemon UID today, so that would make them operators.
    """
    import uvicorn

    state = getattr(app, "state", None)
    if getattr(state, "control_api_mode", None) != MODE_UNIX:
        raise ControlSocketError("App does not enforce Unix peer authentication")
    operators = frozenset(getattr(state, "control_api_operator_uids", ()))
    if os.geteuid() in operators:
        if not allow_daemon_uid:
            raise ControlSocketError(
                "The daemon's own UID is an operator UID; agents share it. "
                "Set VIRTUOSO_WEB_ALLOW_DAEMON_UID_OPERATOR=true only on a single-UID dev host."
            )
        LOGGER.warning("Daemon UID %s is an operator UID: agents running as it are operators", os.geteuid())
    protocol = peer_credential_protocol()
    listener = bind_control_socket(Path(path))
    try:
        config = uvicorn.Config(
            app, fd=listener.fileno(), http=protocol, ws="none", proxy_headers=False,
        )
        uvicorn.Server(config).run()
    finally:
        listener.close()
        try:
            current = os.lstat(path)
            if stat.S_ISSOCK(current.st_mode) and current.st_uid == os.geteuid():
                os.unlink(path)
        except OSError:
            pass
