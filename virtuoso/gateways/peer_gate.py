"""Serve the Web control API on a Unix socket that only named UIDs may use.

The Web gateway has no per-request authentication: every request acts as the
configured principal. Over loopback TCP that means any local process, any
agent included, can act as the operator. On a Unix socket the kernel reports
the connecting process's UID (SO_PEERCRED), so a connection from a UID outside
the allowed set is closed before a single byte of it is parsed.

The socket file is created with mode 0660 regardless of umask. Its group is
left to the service manager (systemd RuntimeDirectory/SocketGroup); this module
never changes ownership.
"""

from __future__ import annotations

import logging
import os
import socket
import stat
import struct
import sys
from pathlib import Path
from typing import Callable, FrozenSet, Iterable, Optional

from uvicorn.protocols.http.h11_impl import H11Protocol

LOGGER = logging.getLogger("virtuoso.web.peer_gate")
SOCKET_MODE = 0o660
_UCRED = struct.Struct("3i")


class ControlSocketError(RuntimeError):
    pass


def peer_credentials(sock) -> tuple[int, int, int]:
    """(pid, uid, gid) of the process on the other end of a Unix socket."""
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _UCRED.size)
    return _UCRED.unpack(raw)


def peer_gate_protocol(
    allowed_uids: Iterable[int],
    on_reject: Optional[Callable[[Optional[int], Optional[int]], None]] = None,
) -> type:
    """An H11Protocol subclass that drops connections from other UIDs."""
    allowed: FrozenSet[int] = frozenset(int(uid) for uid in allowed_uids)
    if not allowed:
        raise ControlSocketError("At least one allowed peer UID is required")
    if not sys.platform.startswith("linux"):
        raise ControlSocketError("Peer credential checks require Linux SO_PEERCRED")

    class PeerCredentialH11Protocol(H11Protocol):
        allowed_peer_uids = allowed

        def connection_made(self, transport) -> None:  # type: ignore[override]
            pid = uid = None
            try:
                sock = transport.get_extra_info("socket")
                if sock is None or sock.family != socket.AF_UNIX:
                    raise ControlSocketError("not a Unix socket")
                pid, uid, _gid = peer_credentials(sock)
                permitted = uid in allowed
            except (OSError, ControlSocketError):
                permitted = False
            # Let uvicorn set up its bookkeeping so the normal close path works,
            # then close before any request data can be read.
            super().connection_made(transport)
            if not permitted:
                LOGGER.warning("Rejected Web control connection from uid=%s pid=%s", uid, pid)
                if on_reject is not None:
                    try:
                        on_reject(uid, pid)
                    except Exception:  # a failing hook must not keep the door open
                        LOGGER.exception("Peer rejection hook failed")
                transport.close()

    return PeerCredentialH11Protocol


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


def serve_unix(app, path: Path, allowed_uids: Iterable[int]) -> None:
    """Run the ASGI app on a peer-checked Unix socket until stopped."""
    import uvicorn

    protocol = peer_gate_protocol(allowed_uids)
    listener = bind_control_socket(Path(path))
    try:
        config = uvicorn.Config(app, fd=listener.fileno(), http=protocol, ws="none")
        uvicorn.Server(config).run()
    finally:
        listener.close()
        try:
            current = os.lstat(path)
            if stat.S_ISSOCK(current.st_mode) and current.st_uid == os.geteuid():
                os.unlink(path)
        except OSError:
            pass
