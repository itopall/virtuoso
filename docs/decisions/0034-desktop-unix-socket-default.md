# ADR 0034: Desktop install serves the control API on a Unix socket by default

Status: **Accepted**, 2026-12-01. Issue #103 (from the desktop audit #88, P0-2
item 3; left out of #91 as a separate behaviour change).

## Context

- `scripts/install_desktop_user.py` installed the service with
  `VIRTUOSO_WEB_BIND=tcp`, `127.0.0.1` and
  `VIRTUOSO_WEB_LEGACY_TCP_PRINCIPAL=true`. In that mode the control API has no
  identity proof: any local process of any UID can act as the operator. The
  browser guard (`virtuoso/gateways/browser_guard.py`) only stops other web
  sites.
- In `unix` mode the kernel reports each connection's UID (`SO_PEERCRED`) and
  `ControlAPIAuthMiddleware` admits only `VIRTUOSO_WEB_ALLOWED_UIDS`
  (`virtuoso/gateways/peer_gate.py`).
- The desktop app is the primary surface and already speaks HTTP over a Unix
  socket (`DesktopApiClient(socket_path=...)`, `virtuoso-desktop --socket`).
- `Settings` accepts one bind mode at a time (`configuration.py`, `tcp` or
  `unix`). Browsers cannot reach a Unix socket.
- In a per-user install the service, the operator and interactive agents share
  one UID. `serve_unix` refuses a daemon UID that is also an operator UID
  unless `VIRTUOSO_WEB_ALLOW_DAEMON_UID_OPERATOR=true`.

## Decision

1. A new desktop install serves the control API on
   `$XDG_RUNTIME_DIR/virtuoso/control.sock`, inside the unit's
   `RuntimeDirectory=virtuoso` (mode `0700`; the socket is `0660`). The env file
   gets `VIRTUOSO_WEB_BIND=unix`, the socket path,
   `VIRTUOSO_WEB_ALLOWED_UIDS=<installing user's UID>` and
   `VIRTUOSO_WEB_ALLOW_DAEMON_UID_OPERATOR=true`. The desktop shortcut opens
   with `--socket`. The installer's health check speaks HTTP over the socket.
2. `--web` (first install only) opts in to today's loopback TCP mode, the only
   one a browser can use. `--port` applies only together with `--web`.
3. Existing installs are not changed: the env file is created once and never
   overwritten (ADR 0032). `install` and `check` warn when the env file selects
   TCP. `migrate-to-unix` switches explicitly:
   - loads the new settings with the installed release first, so nothing
     changes when they are refused;
   - keeps a `0600` copy of the env file as `virtuoso.env.tcp-<UTC stamp>`;
   - replaces only the bind keys in place (other lines, comments and operator
     edits stay), rewrites the unit and the shortcut, restarts a running
     service and waits for the socket to answer;
   - on any failure restores the TCP env file and shortcut and restarts the
     service.
4. A socket path longer than `sun_path` allows (107 bytes) is refused at
   install time instead of failing later at bind.

## Accepted residual risk

`VIRTUOSO_WEB_ALLOW_DAEMON_UID_OPERATOR=true` makes every process running as
the installing user an operator, including unboxed agents. This is the same
trust boundary ADR 0030 accepts as O2 for a single-operator host: that UID can
already change the service's environment, code and credentials. Compared with
legacy TCP the change only narrows access (other UIDs lose it). When the agent
box is on, it hides the socket directory from boxed agents (ADR 0029). Not
acceptable on a shared or multi-user host: there a dedicated service user comes
first.

## Consequences

- The Web UI in a browser is off in a default install; `--web` restores it.
- P2-2 in #88 (CI-gated merge, service upgrade UI) can assume the socket mode.
- Rollback of a migration: stop the service, copy `virtuoso.env.tcp-<stamp>`
  back to `virtuoso.env` and run `install --start`.
- Verified locally: installer tests (default socket, `--web`, refused flag
  combinations, migration success and restore, socket-path limit, HTTP probe
  over a Unix socket), and `server.py` started with the installer's socket
  settings answered `GET /` with 200 over the socket. A real systemd
  `--user` install was not run.
