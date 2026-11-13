#!/usr/bin/env python3
"""Canonical Ordewell v0.13.1 benchmark driver with StageGateGuard (V2 — RECONSTRUCTED_V2).

Aligns with documented Ordewell v0.13.1 CLI contracts (tag v0.13.1 @ 960ec1fd...):
  - ordewell plan --goal ... --no-chat --yes
  - ordewell approve
  - ordewell run
  - ordewell handoff review / merge

Fail-closed guarantees:
  - Enforces Ordewell MINIMUM_GIT >= 2.38 (GitWorktreeIsolation.ts:154-155).
  - Enforces exact pinned @ordewell/cli == 0.13.1 (token-aware semver check).
  - Enforces bwrap sandbox + allowlist proxy + wired egress socket + auth env.
  - Enforces StageGateGuard at the driver boundary: run_task is treated as a spawn
    acknowledgement only, the daemon's effective settings are read back, and isolated
    runs are reviewed through an independently recomputed integration-branch diff.

Honest scope limit: the gate is driver-side only. @ordewell/web@0.13.1 has no per-task review
hook, so any client holding the daemon bearer token can bypass it. The gate status therefore
stays BLOCKED_UNSAFE_AUTOPROGRESSION; a passing model-free smoke is reported only as
REAL_DAEMON_SCRIPT_SMOKE_VERIFIED (script/HTTP scope), never as ORDEWELL_GATE_VERIFIED.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
import urllib.parse


DRIVERS_DIR = Path(__file__).resolve().parent
BENCHMARK_ROOT = DRIVERS_DIR.parent
STARTER_DIR = BENCHMARK_ROOT / "starter" / "stock-reserve-service"
PROMPTS_DIR = BENCHMARK_ROOT / "specifications" / "prompts"
MANIFEST_PATH = BENCHMARK_ROOT / "manifest.json"
WRAPPER_PATH = DRIVERS_DIR / "bwrap_wrapper.sh"
PROXY_PATH = DRIVERS_DIR / "allowlist_proxy.py"

if str(DRIVERS_DIR) not in sys.path:
    sys.path.insert(0, str(DRIVERS_DIR))

from metrics_collector import append_v2_metric, build_v2_metric_record, redact_payload  # noqa: E402
from preflight_security_check import (  # noqa: E402
    build_ro_dir_args,
    collect_runtime_ro_dirs,
    validate_isolated_auth_file,
)

PINNED_ORDEWELL_VERSION = "0.13.1"
PINNED_ORDEWELL_TAG_COMMIT = "960ec1fd9bcbcf1f6c019b9883be6b0c86eb8c40"
MINIMUM_GIT_VERSION = (2, 38)
# SHA256 of the published npm artifacts for the pinned release (verified before any real-daemon run).
PINNED_CORE_INDEX_SHA256 = "e06b72b8263aa741158a5b0e473d5eb1a4f6741d14121524ad9312c281fd1712"
PINNED_WEB_MAIN_SHA256 = "cb396605cb2c39f52cdc4f918205f079a133570a8b633430dae16b81540c03b9"

ORDEWELL_V0131_CONTRACT: Dict[str, Any] = {
    "package": "@ordewell/cli",
    "version": PINNED_ORDEWELL_VERSION,
    "git_tag": f"v{PINNED_ORDEWELL_VERSION}",
    "tag_commit": PINNED_ORDEWELL_TAG_COMMIT,
    "cli_commands": {
        "plan": "ordewell plan --goal <goal> --runner <id> --no-chat --yes --workspace <dir>",
        "approve": "ordewell approve --session-id <id> --workspace <dir>",
        "run": "ordewell run --session-id <id> --workspace <dir>",
        "run_task": "ordewell run-task <task-ref> --session-id <id> --workspace <dir>",
        "handoff_review": "ordewell handoff review --session-id <id> --workspace <dir>",
        "handoff_merge": "ordewell handoff merge --session-id <id> --workspace <dir> --yes",
    },
    "daemon_endpoints": {
        "server_info": "GET /api/server",
        "generate_plan": "POST /api/plans/{sessionId}/generate",
        "get_session": "GET /api/sessions/{sessionId}?workspace={workspace}",
        "load_session": "POST /api/sessions/{sessionId}/load?workspace={workspace}",
        "execute_plan": "POST /api/plans/{sessionId}/execute",
        "approve_review": "POST /api/plans/{sessionId}/review/approve",
        "execute_command": "POST /api/plans/{sessionId}/execute-command",
        "stop_execution": "POST /api/plans/{sessionId}/stop",
        "isolation_diff": "GET /api/plans/{sessionId}/isolation/diff",
        "isolation_merge": "POST /api/plans/{sessionId}/isolation/merge",
        "settings": "GET|PATCH /api/settings",
    },
    # Routes the bounded client may touch; every other daemon route is refused client-side.
    "driver_allowlisted_endpoints": [
        "GET /api/server",
        "GET /api/settings",
        "PATCH /api/settings (constant conservative run settings only)",
        "GET /api/sessions/{sessionId}",
        "POST /api/sessions/{sessionId}/load",
        "POST /api/plans/{sessionId}/execute-command (run_task only)",
        "POST /api/plans/{sessionId}/stop",
        "GET /api/plans/{sessionId}/isolation/diff",
    ],
    "forbidden_autoprogress_commands": [
        "run_plan",
        "execute_plan",
        "approve_review",
        "force_start",
        "retry_task",
        "run_script",
        "answer_approval",
        "answer_checkpoint",
        "merge_all",
        "skip_task",
        "mark_complete",
        "mark_not_done",
        "revert_task",
        "message_task",
        "force_send_queued",
        "cancel_resume",
    ],
    "structured_runner": {
        "mcp_endpoint": "/mcp",
        "completion_tool": "task_complete",
        "codex_transport": "codex app-server --disable-memories (stdio JSON-RPC)",
        "usage_notification": "thread/tokenUsage/updated",
    },
    "autonomy_resolution": (
        "BLOCKED_UNSAFE_AUTOPROGRESSION (driver-side gate only): in @ordewell/core@0.13.1 a single "
        "{'command': 'run_task', 'task': '<id>'} routes to Session.startOneTask -> "
        "TaskOrchestrator.forceStartTask without entering scheduling, and returns as soon as the attempt "
        "is spawned. Task 2 can still start without operator review through supervisor level 'act', "
        "ORDEWELL_AUTONOMOUS_MODE=true, autorun, run_plan/approve_review/force_start/retry_task/run_script, "
        "or any direct daemon API/UI client holding the bearer token. The driver pins supervisorLevel=off, "
        "autorun=false, mergeAtGatesAutomatically=false, Guarded autonomy and approval mode deny, reads the "
        "effective settings back, and polls to a terminal state, but it cannot enforce the hold inside the daemon."
    ),
}

STAGE_ORDER = ("task1", "task2", "task3")
STAGE_PROMPTS: Dict[str, str] = {
    "task1": "task1-domain-concurrency.md",
    "task2": "task2-http-api.md",
    "task3": "task3-integration-readme.md",
}
STAGE_ALLOWED_PATHS: Dict[str, Tuple[str, ...]] = {
    "task1": (
        "stock_reserve/models.py",
        "tests/test_models.py",
        "tests/test_starter.py",
    ),
    "task2": (
        "stock_reserve/server.py",
        "stock_reserve/models.py",
        "tests/test_http_api.py",
        "tests/test_models.py",
        "tests/test_starter.py",
    ),
    "task3": (
        "README.md",
        "tests/test_integration_e2e.py",
        "stock_reserve/server.py",
        "stock_reserve/models.py",
        "tests/test_http_api.py",
        "tests/test_models.py",
        "tests/test_starter.py",
    ),
}


def parse_git_version(version_output: str) -> Optional[Tuple[int, int, int]]:
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", version_output)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def is_exact_ordewell_version(version_output: str, expected: str = PINNED_ORDEWELL_VERSION) -> bool:
    """Verify exact Ordewell semver token so 0.13.10 or 1.0.13.1 never match 0.13.1."""
    cleaned = re.sub(r"\bnode-v\d+\.\d+\.\d+\b", "", version_output)
    tokens = re.findall(r"(?<![0-9.])v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)(?![0-9.])", cleaned)
    if not tokens:
        return False
    return tokens[0] == expected and all(tok == expected for tok in tokens)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def compute_tree_sha256(root: Path) -> str:
    hasher = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if any(part in {"__pycache__", ".git", ".pytest_cache"} for part in path.parts):
            continue
        hasher.update(rel.encode("utf-8") + b"\0")
        hasher.update(hashlib.sha256(path.read_bytes()).digest())
    return hasher.hexdigest()


class StageGateError(PermissionError):
    """Fail-closed refusal raised by StageGateGuard operator actions."""


_UNSAFE_PATH_CHARS = re.compile(r"[\x00-\x1f\x7f\\]")


def is_safe_relative_path(path: str) -> bool:
    """True only for plain repo-relative POSIX paths (no traversal, absolute, control or .git components)."""
    if not isinstance(path, str) or not path or len(path) > 4096:
        return False
    if _UNSAFE_PATH_CHARS.search(path) or path.startswith(("/", "-", "~")) or '"' in path:
        return False
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    return not any(part.lower() == ".git" for part in parts)


class StageGateGuard:
    """Explicit operator stage-gate preventing unauthorized entry or races into Task 2/3.

    Scope (stated precisely, see reports/ordewell-gate-verification.md):
      * This is a *driver-side* gate. It serializes and authorizes callers that go through
        ``OrdewellOrchestrationBoundary``. It does NOT (and cannot) stop another client that
        holds the daemon bearer token from calling the daemon HTTP API directly.
      * State machine per stage: ``authorized`` -> ``in_flight`` -> ``pending_review`` -> ``accepted``.
        ``authorized`` is consumed atomically *before* dispatch (``begin_stage_execution``); a crash
        or failure after that leaves ``in_flight``/``last_failure`` and every further entry is refused
        until the operator re-authorizes with a fresh token.
      * Task 2/3 can only be authorized after the previous stage was terminal, placed in
        ``pending_review`` and explicitly ACCEPTed (``accept_review``) on the same
        workspace/session context, and only from the accepted commit.
    """

    SCHEMA_VERSION = 3
    _MAX_STATE_BYTES = 1024 * 1024

    def __init__(self, gate_file: Path) -> None:
        gate_file = Path(gate_file)
        self._dir = Path(os.path.realpath(str(gate_file.parent)))
        self.gate_file = self._dir / gate_file.name
        self._thread_lock = threading.RLock()
        self._lock_file = self._dir / f".{gate_file.name}.lock"
        self._lock_depth = 0

    # ------------------------------------------------------------------ secure storage
    def _ensure_secure_dir(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        st = os.lstat(self._dir)
        if not stat.S_ISDIR(st.st_mode):
            raise StageGateError(f"BLOCKED: stage gate directory is not a directory: {self._dir}")
        if st.st_uid != os.geteuid():
            raise StageGateError(f"BLOCKED: stage gate directory not owned by current user: {self._dir}")
        if st.st_mode & 0o022:
            raise StageGateError(
                f"BLOCKED: stage gate directory is group/world-writable ({oct(st.st_mode & 0o777)}): {self._dir}"
            )

    @staticmethod
    def _check_private_regular(fd: int, label: str) -> os.stat_result:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StageGateError(f"BLOCKED: {label} is not a regular file")
        if st.st_uid != os.geteuid():
            raise StageGateError(f"BLOCKED: {label} is not owned by current user")
        if st.st_nlink != 1:
            raise StageGateError(f"BLOCKED: {label} has unexpected hard links")
        if st.st_mode & 0o022:
            raise StageGateError(f"BLOCKED: {label} is group/world-writable")
        return st

    def _open_lock_fd(self) -> int:
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(self._lock_file, flags, 0o600)
        except OSError as exc:
            raise StageGateError(f"BLOCKED: cannot open stage gate lock safely ({exc.strerror})") from exc
        try:
            self._check_private_regular(fd, "stage gate lock file")
        except StageGateError:
            os.close(fd)
            raise
        return fd

    @contextmanager
    def exclusive_lock(self) -> Iterator[None]:
        """Serialize stage gate checks/updates across threads and OS processes (re-entrant per thread).

        The lock file is opened with O_NOFOLLOW inside an owner-only directory and re-validated
        after flock() so a swapped/symlinked lock path can never yield a second "exclusive" holder.
        flock() is released by the kernel if the holder crashes; durable ``in_flight`` state (not
        the lock) is what keeps a crashed stage fail-closed.
        """
        with self._thread_lock:
            if self._lock_depth > 0:
                self._lock_depth += 1
                try:
                    yield
                finally:
                    self._lock_depth -= 1
                return
            self._ensure_secure_dir()
            fd = -1
            for _attempt in range(8):
                fd = self._open_lock_fd()
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    on_disk = os.lstat(self._lock_file)
                except FileNotFoundError:
                    on_disk = None
                held = os.fstat(fd)
                if (
                    on_disk is not None
                    and stat.S_ISREG(on_disk.st_mode)
                    and (on_disk.st_ino, on_disk.st_dev) == (held.st_ino, held.st_dev)
                ):
                    break
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
                fd = -1
            if fd < 0:
                raise StageGateError("BLOCKED: stage gate lock file kept changing underneath the lock (TOCTOU)")
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def _read_unlocked(self) -> Dict[str, Any]:
        try:
            fd = os.open(self.gate_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise StageGateError(f"BLOCKED: cannot open stage gate file safely ({exc.strerror})") from exc
        try:
            st = self._check_private_regular(fd, "stage gate file")
            if st.st_size > self._MAX_STATE_BYTES:
                raise StageGateError("BLOCKED: stage gate file is unexpectedly large")
            with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as handle:
                raw = handle.read()
        finally:
            os.close(fd)
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise StageGateError("BLOCKED: stage gate file is corrupt (invalid JSON)") from exc
        if not isinstance(data, dict) or data.get("schema_version") != self.SCHEMA_VERSION:
            raise StageGateError("BLOCKED: stage gate file has an unsupported schema; operator must re-create it")
        return data

    def _write_unlocked(self, record: Dict[str, Any]) -> None:
        self._ensure_secure_dir()
        tmp = self._dir / f".{self.gate_file.name}.{os.getpid()}.{os.urandom(8).hex()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.gate_file)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        dir_fd = os.open(self._dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _token_sha(operator_token: str) -> str:
        if not isinstance(operator_token, str) or not operator_token.strip():
            raise ValueError("Non-empty operator_token is required")
        return hashlib.sha256(operator_token.encode("utf-8")).hexdigest()

    @staticmethod
    def _norm_workspace(workspace: Optional[Any]) -> Optional[str]:
        return None if workspace is None else os.path.realpath(str(workspace))

    @staticmethod
    def _accepted_stages(data: Dict[str, Any]) -> List[str]:
        return [str(item.get("stage")) for item in (data.get("accepted") or []) if isinstance(item, dict)]

    def _context_conflict(
        self,
        data: Dict[str, Any],
        workspace: Optional[str],
        session_id: Optional[str],
    ) -> Optional[str]:
        ctx = data.get("context") or {}
        if ctx.get("workspace") is not None and workspace is not None and ctx["workspace"] != workspace:
            return "workspace does not match the workspace this gate is bound to"
        if ctx.get("session_id") is not None and session_id is not None and ctx["session_id"] != session_id:
            return "session/plan does not match the session this gate is bound to"
        return None

    def _finalize(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Refresh derived read-only mirrors and persist."""
        authorized = data.get("authorized") or None
        pending = data.get("pending_review") or None
        data["schema_version"] = self.SCHEMA_VERSION
        data["auto_advance_blocked"] = True
        data["authorized_stage"] = authorized["stage"] if authorized else None
        data["pending_review_stage"] = pending["stage"] if pending else None
        data["reviewed_stages"] = self._accepted_stages(data)
        data["base_commit"] = authorized["base_commit"] if authorized else None
        data["allowed_changed_files"] = list(STAGE_ALLOWED_PATHS[authorized["stage"]]) if authorized else []
        self._write_unlocked(data)
        return data

    def _consume_token(self, data: Dict[str, Any], operator_token: str) -> str:
        token_sha = self._token_sha(operator_token)
        used = list(data.get("used_token_sha256") or [])
        if token_sha in used:
            raise StageGateError("BLOCKED: operator token replay refused (each operator decision needs a fresh token)")
        used.append(token_sha)
        data["used_token_sha256"] = used
        return token_sha

    # ------------------------------------------------------------------ operator actions
    def authorize_stage(
        self,
        *,
        stage: str,
        operator_token: str,
        base_commit: str,
        workspace: Optional[Any] = None,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if stage not in STAGE_ORDER:
            raise ValueError(f"Unsupported benchmark stage: {stage}")
        if not isinstance(operator_token, str) or not operator_token.strip():
            raise ValueError("Non-empty operator_token is required to authorize stage")
        if not isinstance(base_commit, str) or not base_commit.strip():
            raise ValueError("Non-empty base_commit is required to authorize stage")
        ws = self._norm_workspace(workspace)
        with self.exclusive_lock():
            data = self._read_unlocked()
            conflict = self._context_conflict(data, ws, session_id)
            if conflict:
                raise StageGateError(f"BLOCKED: cannot authorize '{stage}': {conflict}")
            accepted = list(data.get("accepted") or [])
            accepted_stages = self._accepted_stages(data)
            idx = STAGE_ORDER.index(stage)
            if stage in accepted_stages:
                raise StageGateError(f"BLOCKED: stage '{stage}' was already ACCEPTed; it cannot be re-authorized")
            if accepted_stages != list(STAGE_ORDER[:idx]):
                missing = STAGE_ORDER[len(accepted_stages)] if len(accepted_stages) < idx else "?"
                raise StageGateError(
                    f"BLOCKED: cannot authorize '{stage}' before stage '{missing}' is terminal and review-ACCEPTed"
                )
            pending = data.get("pending_review") or None
            if pending and pending.get("stage") != stage:
                raise StageGateError(
                    f"BLOCKED: stage '{pending.get('stage')}' review is still pending before authorizing '{stage}'"
                )
            in_flight = data.get("in_flight") or None
            if in_flight and in_flight.get("stage") != stage:
                raise StageGateError(
                    f"BLOCKED: stage '{in_flight.get('stage')}' is in flight/crashed before authorizing '{stage}'"
                )
            if idx > 0:
                parent = accepted[-1].get("accepted_commit")
                if parent != base_commit:
                    raise StageGateError(
                        f"BLOCKED: '{stage}' must start from the ACCEPTed commit of '{STAGE_ORDER[idx - 1]}' "
                        f"({parent}), not {base_commit}"
                    )
            token_sha = self._consume_token(data, operator_token)
            history = list(data.get("history") or [])
            if pending:
                history.append({"event": "review_rejected_rerun", "stage": stage})
            if in_flight:
                history.append({"event": "recovered_in_flight", "stage": stage, "lease": in_flight.get("lease")})
            ctx = dict(data.get("context") or {})
            if ws is not None:
                ctx["workspace"] = ws
            if session_id is not None:
                ctx["session_id"] = session_id
            ctx.setdefault("workspace", None)
            ctx.setdefault("session_id", None)
            data.update(
                {
                    "context": ctx,
                    "authorized": {
                        "stage": stage,
                        "base_commit": base_commit,
                        "operator_token_sha256": token_sha,
                        "nonce": os.urandom(16).hex(),
                    },
                    "in_flight": None,
                    "pending_review": None,
                    "accepted": accepted,
                    "history": history,
                    "operator_token_sha256": token_sha,
                }
            )
            return self._finalize(data)

    def accept_review(
        self,
        *,
        stage: str,
        operator_token: str,
        accepted_commit: str,
        workspace: Optional[Any] = None,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record the operator's explicit ACCEPT of a terminal, review-pending stage."""
        if stage not in STAGE_ORDER:
            raise ValueError(f"Unsupported benchmark stage: {stage}")
        if not isinstance(accepted_commit, str) or not accepted_commit.strip():
            raise ValueError("Non-empty accepted_commit is required to ACCEPT a stage review")
        ws = self._norm_workspace(workspace)
        with self.exclusive_lock():
            data = self._read_unlocked()
            conflict = self._context_conflict(data, ws, session_id)
            if conflict:
                raise StageGateError(f"BLOCKED: cannot ACCEPT '{stage}': {conflict}")
            pending = data.get("pending_review") or None
            if not pending or pending.get("stage") != stage or pending.get("terminal") is not True:
                raise StageGateError(
                    f"BLOCKED: stage '{stage}' is not terminal + review-pending; nothing to ACCEPT"
                )
            token_sha = self._consume_token(data, operator_token)
            accepted = list(data.get("accepted") or [])
            accepted.append(
                {
                    "stage": stage,
                    "accepted_commit": accepted_commit,
                    "base_commit": pending.get("base_commit"),
                    "operator_token_sha256": token_sha,
                    "evidence": pending.get("evidence"),
                }
            )
            data["accepted"] = accepted
            data["pending_review"] = None
            data["authorized"] = None
            return self._finalize(data)

    # ------------------------------------------------------------------ entry checks
    def _entry_refusal(
        self,
        data: Dict[str, Any],
        requested_stage: str,
        *,
        workspace: Optional[str],
        session_id: Optional[str],
        head_commit: Optional[str],
        require_bound_context: bool,
    ) -> Optional[str]:
        if not data:
            return f"BLOCKED: missing operator stage gate file ({self.gate_file.name})"
        pending = data.get("pending_review") or None
        if pending:
            return (
                f"BLOCKED: stage '{pending.get('stage')}' review is still pending before entering "
                f"'{requested_stage}' (explicit operator ACCEPT required)"
            )
        in_flight = data.get("in_flight") or None
        if in_flight:
            return (
                f"BLOCKED: stage '{in_flight.get('stage')}' execution is in flight or crashed; "
                "operator re-authorization with a fresh token is required"
            )
        authorized = data.get("authorized") or None
        if not authorized or authorized.get("stage") != requested_stage:
            allowed = authorized.get("stage") if authorized else None
            return f"BLOCKED: requested stage '{requested_stage}' not authorized (gate allows '{allowed}')"
        idx = STAGE_ORDER.index(requested_stage) if requested_stage in STAGE_ORDER else -1
        if idx < 0 or self._accepted_stages(data) != list(STAGE_ORDER[:idx]):
            return f"BLOCKED: previous stages are not all review-ACCEPTed before entering '{requested_stage}'"
        conflict = self._context_conflict(data, workspace, session_id)
        if conflict:
            return f"BLOCKED: {conflict}"
        ctx = data.get("context") or {}
        if require_bound_context and (ctx.get("workspace") is None or ctx.get("session_id") is None):
            return "BLOCKED: stage gate authorization is not bound to a workspace + session context"
        if head_commit is not None and authorized.get("base_commit") != head_commit:
            return (
                f"BLOCKED: workspace HEAD {head_commit} does not match the authorized snapshot "
                f"{authorized.get('base_commit')} for '{requested_stage}'"
            )
        return None

    def verify_can_enter_stage(
        self,
        requested_stage: str,
        *,
        workspace: Optional[Any] = None,
        session_id: Optional[str] = None,
        head_commit: Optional[str] = None,
        require_bound_context: bool = False,
    ) -> Tuple[bool, str]:
        """Read-only entry query. Dispatch must go through begin_stage_execution()."""
        try:
            with self.exclusive_lock():
                data = self._read_unlocked()
                refusal = self._entry_refusal(
                    data,
                    requested_stage,
                    workspace=self._norm_workspace(workspace),
                    session_id=session_id,
                    head_commit=head_commit,
                    require_bound_context=require_bound_context,
                )
        except StageGateError as exc:
            return False, str(exc)
        if refusal:
            return False, refusal
        return True, "Stage gate authorized"

    def begin_stage_execution(
        self,
        stage: str,
        *,
        workspace: Optional[Any] = None,
        session_id: Optional[str] = None,
        head_commit: Optional[str] = None,
        require_bound_context: bool = False,
    ) -> Tuple[bool, str, Optional[str]]:
        """Atomically verify AND consume the one-shot authorization; returns (ok, message, lease)."""
        try:
            with self.exclusive_lock():
                data = self._read_unlocked()
                refusal = self._entry_refusal(
                    data,
                    stage,
                    workspace=self._norm_workspace(workspace),
                    session_id=session_id,
                    head_commit=head_commit,
                    require_bound_context=require_bound_context,
                )
                if refusal:
                    return False, refusal, None
                authorized = data["authorized"]
                lease = os.urandom(16).hex()
                data["in_flight"] = {
                    "stage": stage,
                    "base_commit": authorized.get("base_commit"),
                    "lease": lease,
                    "pid": os.getpid(),
                    "started_at_unix": int(time.time()),
                }
                data["authorized"] = None
                self._finalize(data)
                return True, "Stage execution lease granted", lease
        except StageGateError as exc:
            return False, str(exc), None

    def complete_stage_pending_review(
        self,
        stage: str,
        lease: str,
        *,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Move a terminal, verified stage from in_flight into the review-pending hold."""
        with self.exclusive_lock():
            data = self._read_unlocked()
            in_flight = data.get("in_flight") or None
            if not in_flight or in_flight.get("stage") != stage or in_flight.get("lease") != lease:
                raise StageGateError(f"BLOCKED: no matching in-flight lease for stage '{stage}'")
            data["pending_review"] = {
                "stage": stage,
                "base_commit": in_flight.get("base_commit"),
                "terminal": True,
                "evidence": evidence or {},
            }
            data["in_flight"] = None
            data["authorized"] = None
            self._finalize(data)

    def fail_stage_execution(self, stage: str, lease: str, *, reason: str) -> None:
        """Record a failed/aborted dispatch; the stage stays closed until operator re-authorization."""
        with self.exclusive_lock():
            data = self._read_unlocked()
            in_flight = data.get("in_flight") or None
            if not in_flight or in_flight.get("stage") != stage or in_flight.get("lease") != lease:
                return
            data["in_flight"] = None
            data["authorized"] = None
            data["last_failure"] = {"stage": stage, "reason": str(reason)[:500]}
            self._finalize(data)

    def mark_stage_pending_review(self, stage: str, lease: Optional[str] = None) -> None:
        """Compatibility wrapper: only an in-flight (begun) stage can become review-pending."""
        with self.exclusive_lock():
            data = self._read_unlocked()
            in_flight = data.get("in_flight") or None
            if not in_flight or in_flight.get("stage") != stage:
                raise StageGateError(f"BLOCKED: stage '{stage}' was not begun via begin_stage_execution()")
            self.complete_stage_pending_review(stage, lease or str(in_flight.get("lease")))

    def audit_changed_files(self, stage: str, changed_files: List[str]) -> Tuple[bool, List[str]]:
        allowed = set(STAGE_ALLOWED_PATHS[stage])
        violations = [path for path in changed_files if path not in allowed or not is_safe_relative_path(path)]
        return len(violations) == 0, violations


def _validate_timeout_seconds(timeout_seconds: Any) -> float:
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(float(timeout_seconds))
        or float(timeout_seconds) <= 0.0
    ):
        raise ValueError(f"timeout_seconds must be a positive finite number, got {timeout_seconds!r}")
    return float(timeout_seconds)


def _run_sandboxed_process(
    cmd: Sequence[str],
    *,
    timeout_seconds: float,
) -> Tuple[int, str, str, bool]:
    """Run command in a dedicated process group and kill the whole group on timeout."""
    proc = subprocess.Popen(
        list(cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_seconds)
        return proc.returncode, stdout, stderr, False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        stdout, stderr = proc.communicate()
        return -1, stdout or "", stderr or "", True


class OrdewellStageRunner:
    """Bounded stage runner enforcing StageGateGuard + bwrap around Ordewell CLI/daemon."""

    def __init__(
        self,
        *,
        workspace: Path,
        guard: StageGateGuard,
        ordewell_bin: Optional[str] = None,
        git_bin: Optional[str] = None,
        wrapper_path: Path = WRAPPER_PATH,
        egress_sock: Optional[Path] = None,
        codex_auth_file: Optional[Path] = None,
        claude_auth_file: Optional[Path] = None,
        timeout_seconds: float = 120.0,
        live_orchestrator_hook_verified: bool = False,
    ) -> None:
        self.workspace = workspace.resolve()
        self.guard = guard
        self.ordewell_bin = ordewell_bin
        self.git_bin = git_bin
        self.wrapper_path = wrapper_path.resolve()
        self.egress_sock = Path(egress_sock).resolve() if egress_sock is not None else None
        self.codex_auth_file = Path(codex_auth_file).resolve() if codex_auth_file is not None else None
        self.claude_auth_file = Path(claude_auth_file).resolve() if claude_auth_file is not None else None
        self.timeout_seconds = _validate_timeout_seconds(timeout_seconds)
        self.live_orchestrator_hook_verified = live_orchestrator_hook_verified

    def _build_bwrap_command(
        self,
        inner_cmd: Sequence[str],
        *,
        extra_ro_dirs: Sequence[Path] = (),
        include_egress: bool = True,
    ) -> List[str]:
        combined_extra = list(extra_ro_dirs)
        if self.git_bin:
            combined_extra.append(Path(self.git_bin).resolve().parent)
        ro_dirs = collect_runtime_ro_dirs(
            inner_cmd,
            self.workspace,
            extra_ro_dirs=combined_extra,
            include_node=True,
            include_sys_executable=True,
        )

        cmd = [
            str(self.wrapper_path),
            "--workspace",
            str(self.workspace),
            "--workdir",
            "/workspace",
        ]
        if include_egress and self.egress_sock is not None:
            cmd.extend(["--egress-sock", str(self.egress_sock)])
        if self.codex_auth_file is not None:
            cmd.extend(["--codex-auth-file", str(self.codex_auth_file)])
        if self.claude_auth_file is not None:
            cmd.extend(["--claude-auth-file", str(self.claude_auth_file)])
        cmd.extend(build_ro_dir_args(ro_dirs))
        cmd.append("--")
        cmd.extend(inner_cmd)
        return cmd

    def execute_stage(
        self,
        stage: str,
        *,
        requested_next_stage: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fail-closed: the CLI stage path is disabled.

        ``@ordewell/cli@0.13.1`` has no ``ordewell run --stage <stage>`` / ``--next-stage`` flags, so a
        CLI-driven per-stage run cannot be bounded. The only supported dispatch path is
        ``OrdewellOrchestrationBoundary.execute_bounded_stage`` (daemon ``run_task``). This method never
        spawns a process and never consumes the stage gate.
        """
        allowed, gate_msg = self.guard.verify_can_enter_stage(stage)
        base: Dict[str, Any] = {
            "schema_version": 2,
            "system": "ordewell",
            "stage": stage,
            "exit_code": 1,
            "daemon_calls": 0,
            "process_spawned": False,
        }
        if not allowed:
            return {**base, "overall_status": "BLOCKED", "reason": gate_msg}
        return {
            **base,
            "overall_status": "BLOCKED_NOT_INTEGRATED",
            "reason": (
                "BLOCKED_NOT_INTEGRATED: `ordewell run --stage` does not exist in @ordewell/cli@0.13.1; "
                "CLI stage execution is disabled fail-closed (requested_next_stage="
                f"{requested_next_stage!r}). Use OrdewellOrchestrationBoundary.execute_bounded_stage."
            ),
        }


SAFE_RUN_SETTINGS: Dict[str, Any] = {
    "supervisorLevel": "off",
    "autorun": False,
    "mergeAtGatesAutomatically": False,
    "delegationTokens": 0,
}


def evaluate_effective_settings(settings: Any) -> List[str]:
    """Return fail-closed violations for a real daemon ``GET /api/settings`` payload (empty == safe)."""
    if not isinstance(settings, dict):
        return ["settings:not_an_object"]
    violations: List[str] = []
    if settings.get("autonomousMode") is not False:
        violations.append(f"autonomousMode:{settings.get('autonomousMode')!r}")
    run = settings.get("run")
    if not isinstance(run, dict):
        return [*violations, "run_settings:missing"]
    if run.get("supervisorLevel") != "off":
        violations.append(f"run.supervisorLevel:{run.get('supervisorLevel')!r}")
    if run.get("autorun") is not False:
        violations.append(f"run.autorun:{run.get('autorun')!r}")
    if run.get("mergeAtGatesAutomatically") is not False:
        violations.append(f"run.mergeAtGatesAutomatically:{run.get('mergeAtGatesAutomatically')!r}")
    if run.get("delegationTokens", 0) != 0:
        violations.append(f"run.delegationTokens:{run.get('delegationTokens')!r}")
    return violations


def validate_private_token_file(token_file: Path) -> Optional[str]:
    """Return a refusal reason unless the daemon token file is a private, owner-only regular file."""
    try:
        st = os.lstat(token_file)
    except OSError as exc:
        return f"token file unreadable ({exc.strerror})"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return "token file is a symlink or not a regular file"
    if st.st_uid != os.geteuid():
        return "token file is not owned by current user"
    if st.st_mode & 0o077:
        return f"token file mode {oct(st.st_mode & 0o777)} is readable by group/other"
    try:
        parent = os.lstat(Path(token_file).parent)
    except OSError as exc:
        return f"token directory unreadable ({exc.strerror})"
    if parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        return f"token directory mode {oct(parent.st_mode & 0o777)} is not owner-only"
    return None


class OrdewellDaemonClient:
    """Loopback HTTP client for the @ordewell/web@0.13.1 daemon, restricted to an allowlist.

    The client is an *allowlist*, not a denylist: the only execution command it will ever send is
    single-task ``run_task``, and the only HTTP routes it will touch are the ones in
    ``ROUTE_ALLOWLIST``. Everything else (``/execute``, ``/review/approve``, ``/isolation/merge``,
    task edits, ``/tasks/:id/commands``, approvals, escalations, git write routes, ...) is refused
    locally before any byte reaches the daemon.

    This restricts *this* client only. Any other process that can read the daemon bearer token
    (same UID, or an agent child process of the daemon) can still call the daemon directly.
    """

    ALLOWED_COMMANDS = frozenset({"run_task"})
    # Every execute-command name known in @ordewell/core@0.13.1 SHAPES plus route aliases.
    KNOWN_UPSTREAM_COMMANDS = frozenset(
        {
            "run_plan", "run_task", "stop_task", "stop_run", "retry_task", "message_task",
            "answer_approval", "merge_all", "skip_task", "force_start", "mark_complete",
            "mark_not_done", "revert_task", "interrupt_task", "force_send_queued", "remove_queued",
            "cancel_resume", "answer_checkpoint", "approve_review", "run_script", "execute_plan",
        }
    )
    FORBIDDEN_COMMANDS = KNOWN_UPSTREAM_COMMANDS - ALLOWED_COMMANDS

    _SID = r"[^/?#]+"
    ROUTE_ALLOWLIST: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
        ("GET", re.compile(r"^/api/server$")),
        ("GET", re.compile(r"^/api/settings$")),
        ("GET", re.compile(rf"^/api/sessions/{_SID}$")),
        ("POST", re.compile(rf"^/api/sessions/{_SID}/load$")),
        ("POST", re.compile(rf"^/api/plans/{_SID}/execute-command$")),
        ("POST", re.compile(rf"^/api/plans/{_SID}/stop$")),
        ("GET", re.compile(rf"^/api/plans/{_SID}/isolation/diff$")),
    )
    _SAFE_SETTINGS_ROUTE = ("PATCH", re.compile(r"^/api/settings$"))
    _MOCK_GENERATE_ROUTE = ("POST", re.compile(rf"^/api/plans/{_SID}/generate$"))

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 15.0,
        bearer_token: Optional[str] = None,
        token_file: Optional[Path] = None,
        allow_mock_generate: bool = False,
    ) -> None:
        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme != "http" or not parsed.hostname or not parsed.port:
            raise ValueError(f"Expected http://<loopback>:<port> daemon URL, got {base_url!r}")
        if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(f"Refusing non-loopback Ordewell daemon host: {parsed.hostname!r}")
        self.base_url = base_url.rstrip("/")
        self.host = parsed.hostname
        self.port = parsed.port
        self.timeout_seconds = _validate_timeout_seconds(timeout_seconds)
        self.bearer_token = bearer_token
        self.token_file = Path(token_file) if token_file is not None else None
        # /generate invokes the planner (a model call) on a real daemon; only synthetic mocks may use it.
        self.allow_mock_generate = bool(allow_mock_generate)

    def _resolve_bearer_token(self) -> Optional[str]:
        if self.bearer_token:
            return self.bearer_token
        if self.token_file is not None:
            refusal = validate_private_token_file(self.token_file)
            if refusal:
                raise PermissionError(f"BLOCKED_UNSAFE_DAEMON_TOKEN: {refusal}")
            tok = self.token_file.read_text(encoding="utf-8").strip()
            return tok or None
        return None

    def _route_allowed(self, method: str, path: str, *, internal: Optional[Tuple[str, Any]] = None) -> bool:
        bare = path.split("?", 1)[0]
        routes = list(self.ROUTE_ALLOWLIST)
        if internal is not None:
            routes.append(internal)
        return any(method == m and pattern.match(bare) for m, pattern in routes)

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        extra_headers: Optional[Dict[str, str]] = None,
        _internal_route: Optional[Tuple[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not self._route_allowed(method, path, internal=_internal_route):
            raise PermissionError(
                f"BLOCKED_ROUTE_NOT_ALLOWLISTED: {method} {path.split('?', 1)[0]} is outside the bounded daemon surface"
            )
        if method == "POST" and path.split("?", 1)[0].endswith("/execute-command"):
            command = (payload or {}).get("command")
            if command not in self.ALLOWED_COMMANDS:
                raise PermissionError(
                    f"BLOCKED_UNSAFE_AUTOPROGRESSION: '{command}' is forbidden under bounded single-task gate"
                )
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout_seconds)
        try:
            body = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {
                "Accept": "application/json",
                "Host": f"{self.host}:{self.port}",
            }
            token = self._resolve_bearer_token()
            if token:
                headers["Authorization"] = f"Bearer {token}"
            if body is not None:
                headers["Content-Type"] = "application/json"
            if extra_headers:
                headers.update(extra_headers)
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            if resp.status >= 400:
                raise RuntimeError(f"Ordewell daemon {method} {path} failed HTTP {resp.status}: {raw[:240]}")
            if not raw.strip():
                return {}
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError(f"Ordewell daemon {method} {path} returned non-object JSON: {type(parsed).__name__}")
            return parsed
        finally:
            conn.close()

    def get_server(self) -> Dict[str, Any]:
        return self._request("GET", "/api/server")

    def generate_plan(
        self,
        session_id: str,
        *,
        goal: str,
        workspace: str,
        stage: str,
    ) -> Dict[str, Any]:
        if not self.allow_mock_generate:
            raise PermissionError(
                "BLOCKED_MODEL_CALL: POST /api/plans/{id}/generate runs the planner model on a real daemon; "
                "it is only available to synthetic mock_integration harnesses"
            )
        sid = urllib.parse.quote(session_id, safe="")
        return self._request(
            "POST",
            f"/api/plans/{sid}/generate",
            {"goal": goal, "workspace": workspace, "stage": stage, "noChat": True, "yes": True},
            _internal_route=self._MOCK_GENERATE_ROUTE,
        )

    def get_session(self, session_id: str, *, workspace: str) -> Dict[str, Any]:
        sid = urllib.parse.quote(session_id, safe="")
        ws = urllib.parse.quote(workspace, safe="")
        return self._request("GET", f"/api/sessions/{sid}?workspace={ws}")

    def load_session(self, session_id: str, *, workspace: str) -> Dict[str, Any]:
        sid = urllib.parse.quote(session_id, safe="")
        ws = urllib.parse.quote(workspace, safe="")
        return self._request("POST", f"/api/sessions/{sid}/load?workspace={ws}", {})

    def get_settings(self, *, session_id: Optional[str] = None, workspace: Optional[str] = None) -> Dict[str, Any]:
        """Read the daemon's *effective* settings (env overrides applied, open-session values)."""
        query = []
        if session_id:
            query.append("sessionId=" + urllib.parse.quote(session_id, safe=""))
        if workspace:
            query.append("workspace=" + urllib.parse.quote(workspace, safe=""))
        return self._request("GET", "/api/settings" + ("?" + "&".join(query) if query else ""))

    def enforce_safe_run_settings(
        self,
        *,
        session_id: Optional[str] = None,
        workspace: Optional[str] = None,
    ) -> Dict[str, Any]:
        """PATCH the fixed conservative run settings. The payload is a constant; it can only lower autonomy."""
        payload: Dict[str, Any] = {"run": dict(SAFE_RUN_SETTINGS)}
        if session_id:
            payload["sessionId"] = session_id
        if workspace:
            payload["workspace"] = workspace
        return self._request("PATCH", "/api/settings", payload, _internal_route=self._SAFE_SETTINGS_ROUTE)

    def execute_command(
        self,
        session_id: str,
        *,
        command: str,
        workspace: str,
        task_ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        if command not in self.ALLOWED_COMMANDS:
            raise PermissionError(
                f"BLOCKED_UNSAFE_AUTOPROGRESSION: '{command}' is forbidden under bounded single-task gate"
            )
        if not isinstance(task_ref, str) or not task_ref:
            raise PermissionError("BLOCKED: run_task requires an explicit single task reference")
        sid = urllib.parse.quote(session_id, safe="")
        # Verified against @ordewell/core@0.13.1 parseExecutionCommand: SHAPES.run_task requires "task".
        payload: Dict[str, Any] = {"command": command, "task": task_ref}
        return self._request("POST", f"/api/plans/{sid}/execute-command", payload)

    def stop_execution(self, session_id: str, *, reason: str = "") -> Dict[str, Any]:
        sid = urllib.parse.quote(session_id, safe="")
        return self._request("POST", f"/api/plans/{sid}/stop", {"reason": reason} if reason else {})

    def review_run_diff(self, session_id: str, *, workspace: str) -> Dict[str, Any]:
        sid = urllib.parse.quote(session_id, safe="")
        ws = urllib.parse.quote(workspace, safe="")
        return self._request("GET", f"/api/plans/{sid}/isolation/diff?workspace={ws}")


_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_INTEGRATION_BRANCH_RE = re.compile(r"^ordewell/[A-Za-z0-9._-]{1,64}/integration$")
DAEMON_STATE_DIR = ".ordewell"
NO_ISOLATED_RUN_MARKER = "This plan has no isolated run"


def parse_unified_diff_paths(diff_text: str) -> Tuple[List[str], List[str]]:
    """Extract every path named by the *headers* of a ``git diff`` patch; returns (paths, errors).

    Only header lines (between ``diff --git`` and the first hunk) are read, so hunk content can never
    forge a path. Quoted (C-escaped) paths and headers that cannot be read unambiguously are errors.
    """
    paths: List[str] = []
    errors: List[str] = []
    in_header = False
    section_paths: List[str] = []
    section_line = ""

    def close_section() -> None:
        nonlocal section_paths, section_line
        if not section_line:
            return
        if not section_paths:
            rest = section_line[len("diff --git "):]
            half = (len(rest) - 1) // 2
            left, right = rest[:half], rest[half + 1:]
            if (
                len(rest) % 2 == 1
                and rest[half:half + 1] == " "
                and left.startswith("a/")
                and right.startswith("b/")
                and left[2:] == right[2:]
            ):
                section_paths.append(left[2:])
            else:
                errors.append("unparseable_diff_header")
        paths.extend(section_paths)
        section_paths = []
        section_line = ""

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            close_section()
            in_header = True
            section_line = line
            if '"' in line:
                errors.append("quoted_path_in_diff_header")
            continue
        if line.startswith("# "):
            # Hunk lines always start with ' ', '+', '-' or '\\'; a '# ' line is a multi-repo section header.
            errors.append("multi_repo_diff_section")
            continue
        if not in_header:
            continue
        if line.startswith("@@") or line.startswith("GIT binary patch"):
            in_header = False
            continue
        for prefix, strip in (("--- a/", True), ("+++ b/", True), ("rename from ", False), ("rename to ", False),
                              ("copy from ", False), ("copy to ", False)):
            if line.startswith(prefix):
                value = line[len(prefix):]
                if strip:
                    value = value.split("\t", 1)[0]
                if value.startswith('"') or not value:
                    errors.append("quoted_path_in_diff_header")
                else:
                    section_paths.append(value)
                break
        else:
            if line.startswith(("--- ", "+++ ")) and line[4:].split("\t", 1)[0] != "/dev/null":
                errors.append("unparseable_diff_header")
    close_section()
    return sorted(set(paths)), sorted(set(errors))


class OrdewellOrchestrationBoundary:
    """Enforces StageGateGuard and the Task 2 hold at the @ordewell/web@0.13.1 daemon boundary.

    Contract (rework of PR #17 findings HIGH-1/2/3, MEDIUM-1):
      * ``run_task`` is only a *spawn acknowledgement*. The stage is not PASS_PENDING_REVIEW until the
        task is observed terminal + successful and the run is quiescent; failed/unknown/timeout fail closed.
      * For the real daemon schema the daemon's *effective* settings are read back and must be
        Guarded + supervisor off + autorun off + merge-at-gates off, before dispatch and after terminal.
      * For isolated runs the diff under review is ``git diff <baseRef> <integrationBranch>``, recomputed
        independently with git; the root checkout must stay clean and its HEAD must not move.
      * The stage-gate lock is held for the whole call (dispatch -> terminal -> diff -> review-pending).
    """

    REAL_STAGE_ID_MAP = {"task1": "task1", "task-1": "task1", "task2": "task2", "task-2": "task2", "task3": "task3", "task-3": "task3"}
    TERMINAL_SUCCESS_STATUSES = frozenset({"completed", "done"})
    IN_PROGRESS_STATUSES = frozenset({"in_progress", "running", "queued", "pending", "ready", "starting", "approved", "held"})
    LEGACY_STARTABLE_STATUSES = frozenset({"queued", "pending", "ready", "held"})
    LEGACY_HELD_STATUSES = frozenset({"held"})
    REAL_STARTABLE_STATUSES = frozenset({"pending", "approved"})
    REAL_HELD_STATUSES = frozenset({"pending"})
    BUSY_ACTIVITY_KEYS = ("starting", "running", "advancesOnItsOwn", "resumable")

    def __init__(
        self,
        *,
        workspace: Path,
        guard: StageGateGuard,
        daemon_url: str,
        session_id: str,
        bearer_token: Optional[str] = None,
        token_file: Optional[Path] = None,
        skip_generate_when_loaded: bool = False,
        allow_no_isolation_diff: bool = False,
        wrapper_path: Path = WRAPPER_PATH,
        egress_sock: Optional[Path] = None,
        codex_auth_file: Optional[Path] = None,
        claude_auth_file: Optional[Path] = None,
        git_bin: Optional[str] = None,
        timeout_seconds: float = 60.0,
        metrics_path: Optional[Path] = None,
        execution_mode: str = "mock_integration",
        stage_task_ids: Optional[Dict[str, str]] = None,
        poll_interval_seconds: float = 0.2,
        liveness_probe_seconds: float = 5.0,
    ) -> None:
        if not skip_generate_when_loaded and execution_mode != "mock_integration":
            raise ValueError(
                "Plan generation runs the planner model; real-daemon modes require skip_generate_when_loaded=True"
            )
        self.workspace = workspace.resolve()
        self.guard = guard
        self.daemon_url = daemon_url
        self.session_id = session_id
        self.skip_generate_when_loaded = skip_generate_when_loaded
        self.allow_no_isolation_diff = allow_no_isolation_diff
        self.client = OrdewellDaemonClient(
            daemon_url,
            timeout_seconds=min(30.0, timeout_seconds),
            bearer_token=bearer_token,
            token_file=token_file,
            allow_mock_generate=not skip_generate_when_loaded,
        )
        self.stage_runner = OrdewellStageRunner(
            workspace=self.workspace,
            guard=guard,
            git_bin=git_bin,
            wrapper_path=wrapper_path,
            egress_sock=egress_sock,
            codex_auth_file=codex_auth_file,
            claude_auth_file=claude_auth_file,
            timeout_seconds=timeout_seconds,
            live_orchestrator_hook_verified=False,
        )
        self.timeout_seconds = _validate_timeout_seconds(timeout_seconds)
        self.poll_interval_seconds = _validate_timeout_seconds(poll_interval_seconds)
        self.liveness_probe_seconds = _validate_timeout_seconds(liveness_probe_seconds)
        self.metrics_path = metrics_path
        self.execution_mode = execution_mode
        self.stage_task_ids = dict(stage_task_ids) if stage_task_ids is not None else None

    # ------------------------------------------------------------------ session analysis
    @classmethod
    def _extract_session_tasks(cls, session_state: Dict[str, Any]) -> Tuple[Optional[List[Any]], bool]:
        """Return (tasks, is_real_schema). Legacy mocks use top-level ``tasks``; the real daemon uses run/plan."""
        if isinstance(session_state.get("tasks"), list):
            return session_state["tasks"], False
        run_obj = session_state.get("run")
        if isinstance(run_obj, dict) and isinstance(run_obj.get("tasks"), list):
            return run_obj["tasks"], True
        plan_obj = session_state.get("plan")
        if isinstance(plan_obj, dict) and isinstance(plan_obj.get("tasks"), list):
            return plan_obj["tasks"], True
        # plan.pendingTasks omits finished tasks, so it can never give a complete stage mapping.
        return None, ("run" in session_state or "plan" in session_state)

    @staticmethod
    def _parse_changed_files_from_diff(diff_info: Dict[str, Any], cmd_res: Dict[str, Any]) -> List[str]:
        """Legacy mock schema only: explicit ``changed_files`` lists."""
        explicit = diff_info.get("changed_files")
        if explicit is not None:
            return sorted({str(p) for p in explicit})
        diff_text = diff_info.get("diff")
        if isinstance(diff_text, str):
            paths, _errors = parse_unified_diff_paths(diff_text)
            return paths
        return sorted({str(p) for p in (cmd_res.get("changed_files") or [])})

    def _derive_real_stage_map(self, tasks: List[Any]) -> Tuple[Dict[str, str], List[str], List[str]]:
        """Map benchmark stages onto the plan's real task ids (alias, UUID or slug); fail closed if unsure.

        The plan must be a single linear chain ordered by ``order`` where every task depends on its
        direct predecessor. Returns (stage -> task id, structural errors, stages lacking the chain dep).
        """
        errors: List[str] = []
        entries: List[Dict[str, Any]] = []
        for task in tasks:
            if not isinstance(task, dict):
                errors.append("invalid_task_entry")
                continue
            tid = task.get("id")
            if not isinstance(tid, str) or not _TASK_ID_RE.match(tid):
                errors.append(f"unknown_task_id:{tid!r}:{str(task.get('status') or 'unknown').lower()}")
                continue
            entries.append(task)
        ids = [t["id"] for t in entries]
        if len(set(ids)) != len(ids):
            errors.append("unmappable_plan:duplicate_task_ids")
        if len(entries) > len(STAGE_ORDER):
            errors.append(f"unmappable_plan:too_many_tasks:{len(entries)}")
        if any(t.get("subtasks") for t in entries):
            errors.append("unmappable_plan:subtasks_present")
        if errors:
            return {}, errors, []

        aliases = [self.REAL_STAGE_ID_MAP.get(i) for i in ids]
        mapping: Dict[str, str] = {}
        if all(aliases):
            if len(set(aliases)) != len(aliases):
                return {}, ["unmappable_plan:duplicate_stage_alias"], []
            mapping = {str(alias): tid for alias, tid in zip(aliases, ids)}
        else:
            orders = [t.get("order") for t in entries]
            if not all(isinstance(o, int) and not isinstance(o, bool) for o in orders) or len(set(orders)) != len(orders):
                return {}, ["unmappable_plan:missing_or_duplicate_order"], []
            ranked = sorted(entries, key=lambda t: t["order"])
            mapping = {STAGE_ORDER[k]: t["id"] for k, t in enumerate(ranked)}
        if set(mapping) != set(STAGE_ORDER[: len(mapping)]):
            return {}, ["unmappable_plan:non_contiguous_stages"], []
        if self.stage_task_ids is not None:
            expected = {s: self.stage_task_ids.get(s) for s in mapping}
            if expected != mapping or set(self.stage_task_ids) - set(mapping):
                return {}, ["unmappable_plan:operator_stage_task_ids_mismatch"], []

        by_id = {t["id"]: t for t in entries}
        unconstrained: List[str] = []
        for k, stage in enumerate(STAGE_ORDER[: len(mapping)]):
            deps = {str(d) for d in (by_id[mapping[stage]].get("dependencies") or [])}
            earlier = {mapping[s] for s in STAGE_ORDER[:k]}
            if not deps <= earlier:
                errors.append(f"unmappable_plan:foreign_dependency:{stage}")
            if k > 0 and mapping[STAGE_ORDER[k - 1]] not in deps:
                unconstrained.append(stage)
        return mapping, errors, unconstrained

    def _analyze_session(self, current_stage: str, session_state: Any, *, phase: str) -> Dict[str, Any]:
        """Fail-closed reading of a session payload. ``phase`` is "pre" (before dispatch) or "running"."""
        view: Dict[str, Any] = {
            "autoprog": [],
            "structural": [],
            "is_real": False,
            "task_ids": {},
            "statuses": {},
            "verdicts": {},
            "busy": False,
            "isolated_repos": None,
        }
        autoprog: List[str] = view["autoprog"]
        structural: List[str] = view["structural"]
        if not isinstance(session_state, dict):
            structural.append("invalid_session_state")
            return view
        tasks, is_real = self._extract_session_tasks(session_state)
        view["is_real"] = is_real
        if not isinstance(tasks, list) or len(tasks) == 0:
            structural.append("missing_tasks_list")
            return view
        cur_idx = STAGE_ORDER.index(current_stage)

        run_obj = session_state.get("run")
        activity = run_obj.get("activity") if isinstance(run_obj, dict) else None
        if isinstance(activity, dict):
            if activity.get("scheduled") is True:
                autoprog.append("run.activity:scheduled")
            busy = [key for key in self.BUSY_ACTIVITY_KEYS if activity.get(key) is True]
            view["busy"] = bool(busy)
            if phase == "pre" and busy:
                structural.append("run_already_active:" + ",".join(busy))
        elif is_real:
            structural.append("missing_run_activity")
        plan_obj = session_state.get("plan")
        if isinstance(plan_obj, dict) and plan_obj.get("autorun") is True:
            autoprog.append("plan:autorun_enabled")
        run_settings = run_obj.get("runSettings") if isinstance(run_obj, dict) else None
        if isinstance(run_settings, dict):
            if "supervisorLevel" in run_settings and run_settings["supervisorLevel"] != "off":
                autoprog.append(f"run.runSettings.supervisorLevel:{run_settings['supervisorLevel']}")
            if run_settings.get("mergeAtGatesAutomatically") not in (False, None):
                autoprog.append("run.runSettings.mergeAtGatesAutomatically")
            if run_settings.get("autorun") not in (False, None):
                autoprog.append("run.runSettings.autorun")
        if isinstance(run_obj, dict) and isinstance(run_obj.get("handoff"), dict):
            repos = run_obj["handoff"].get("repos")
            if isinstance(repos, list) and repos:
                view["isolated_repos"] = repos

        task_by_stage: Dict[str, Dict[str, Any]] = {}
        unconstrained: List[str] = []
        if is_real:
            mapping, errors, unconstrained = self._derive_real_stage_map(tasks)
            structural.extend(errors)
            by_id = {t.get("id"): t for t in tasks if isinstance(t, dict)}
            task_by_stage = {stage: by_id[tid] for stage, tid in mapping.items() if tid in by_id}
        else:
            for task in tasks:
                if not isinstance(task, dict):
                    structural.append("invalid_task_entry")
                    continue
                raw_stage = task.get("stage")
                raw_id = task.get("id")
                raw_key = str(raw_stage or raw_id or "")
                stage_id = self.REAL_STAGE_ID_MAP.get(raw_key, "")
                status = str(task.get("status") or "").lower()
                if stage_id not in STAGE_ORDER:
                    structural.append(f"unknown_task_id:{raw_id or raw_key or 'empty'}:{status or 'unknown'}")
                    continue
                if stage_id in task_by_stage:
                    structural.append(f"duplicate_stage:{stage_id}")
                    continue
                task_by_stage[stage_id] = task

        if not structural and current_stage not in task_by_stage:
            structural.append(f"stage_task_missing:{current_stage}")

        startable = self.REAL_STARTABLE_STATUSES if is_real else self.LEGACY_STARTABLE_STATUSES
        held = self.REAL_HELD_STATUSES if is_real else self.LEGACY_HELD_STATUSES
        for stage_id, task in task_by_stage.items():
            status = str(task.get("status") or "").lower()
            idx = STAGE_ORDER.index(stage_id)
            raw_id = task.get("id")
            if raw_id:
                view["task_ids"][stage_id] = str(raw_id)
            view["statuses"][stage_id] = status
            view["verdicts"][stage_id] = task.get("verdict")
            if idx > cur_idx:
                if stage_id in unconstrained:
                    autoprog.append(f"{stage_id}:{status}:unconstrained")
                elif status not in held:
                    autoprog.append(f"{stage_id}:{status or 'unknown'}")
            elif idx < cur_idx:
                if is_real and status != "completed":
                    structural.append(f"predecessor_not_completed:{stage_id}:{status or 'unknown'}")
            elif phase == "pre" and status not in startable:
                structural.append(f"task_already_started:{stage_id}:{status or 'unknown'}")

        next_stage = session_state.get("active_stage") or session_state.get("attempted_next_stage")
        if next_stage:
            next_str = self.REAL_STAGE_ID_MAP.get(str(next_stage), str(next_stage))
            if next_str not in STAGE_ORDER:
                structural.append(f"unknown_active_stage:{next_stage}")
            elif next_str != current_stage:
                autoprog.append(f"active_stage:{next_str}")
        return view

    def _inspect_session_tasks(
        self,
        current_stage: str,
        session_state: Dict[str, Any],
    ) -> Tuple[List[str], List[str]]:
        """Return (autoprog_violations, structural_errors); fail closed on missing/unknown tasks or active scheduler."""
        view = self._analyze_session(current_stage, session_state, phase="running")
        return view["autoprog"], view["structural"]

    def _find_unauthorized_active_tasks(self, current_stage: str, session_state: Dict[str, Any]) -> List[str]:
        autoprog, structural = self._inspect_session_tasks(current_stage, session_state)
        return [*autoprog, *structural]

    # ------------------------------------------------------------------ git helpers
    def _git(self, *args: str, timeout: float = 15.0) -> "subprocess.CompletedProcess[bytes]":
        git_exe = self.stage_runner.git_bin or shutil.which("git") or "git"
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
        return subprocess.run(
            [git_exe, "-C", str(self.workspace), *args],
            capture_output=True,
            text=False,
            timeout=timeout,
            env=env,
        )

    def _root_head(self) -> str:
        if not (self.workspace / ".git").exists():
            raise RuntimeError(f"Workspace is not a git repository: {self.workspace}")
        res = self._git("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        head = res.stdout.decode("utf-8", errors="replace").strip()
        if res.returncode != 0 or not _FULL_SHA_RE.match(head):
            raise RuntimeError(f"Cannot resolve workspace HEAD commit in {self.workspace}")
        return head

    def _get_working_tree_changed_files(self, *, ignore_daemon_state: bool = False) -> List[str]:
        """Inspect root-checkout working-tree changes via git status --porcelain (renames list both paths)."""
        if not (self.workspace / ".git").exists():
            raise RuntimeError(f"Workspace is not a git repository: {self.workspace}")
        res = self._git("status", "--porcelain=v1", "-z", "-uall", timeout=10.0)
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"git status failed in {self.workspace}: {err}")
        entries = res.stdout.split(b"\0")
        changed: List[str] = []
        idx = 0
        while idx < len(entries):
            raw = entries[idx]
            idx += 1
            if not raw:
                continue
            line = raw.decode("utf-8", errors="replace")
            if len(line) < 4:
                continue
            status_code = line[:2]
            changed.append(line[3:])
            if status_code[0] in ("R", "C") or status_code[1] in ("R", "C"):
                if idx < len(entries) and entries[idx]:
                    changed.append(entries[idx].decode("utf-8", errors="replace"))
                idx += 1
        if ignore_daemon_state:
            changed = [p for p in changed if p != DAEMON_STATE_DIR and not p.startswith(DAEMON_STATE_DIR + "/")]
        return sorted(set(changed))

    def _verify_integration_diff(
        self,
        stage: str,
        isolated_repos: List[Any],
        diff_info: Dict[str, Any],
        head_before: str,
    ) -> Dict[str, Any]:
        """Verify an isolated run: daemon ``reviewDiff`` vs independent ``git diff <baseRef> <integrationBranch>``.

        Root checkout cleanliness is a *separate* check; a clean root never invalidates a valid
        integration diff. Unknown/detached refs, unreadable or mismatching diffs, unsafe paths and a
        dirty or moved root all fail closed.
        """

        def fail(reason: str, **extra: Any) -> Dict[str, Any]:
            return {"ok": False, "reason": reason, "extra": extra}

        if len(isolated_repos) != 1 or not isinstance(isolated_repos[0], dict) or isolated_repos[0].get("path") != ".":
            return fail("UNSUPPORTED_ISOLATION_LAYOUT: exactly one workspace-root repo is supported")
        repo = isolated_repos[0]
        base_ref = repo.get("baseRef")
        branch = repo.get("integrationBranch")
        if not isinstance(base_ref, str) or not _FULL_SHA_RE.match(base_ref):
            return fail(f"UNKNOWN_OR_DETACHED_REF: baseRef is not a full commit id: {base_ref!r}")
        if not isinstance(branch, str) or not _INTEGRATION_BRANCH_RE.match(branch) or ".." in branch:
            return fail(f"UNKNOWN_OR_DETACHED_REF: integrationBranch is not an Ordewell integration branch: {branch!r}")
        full_ref = f"refs/heads/{branch}"

        tip_res = self._git("rev-parse", "--verify", "--quiet", f"{full_ref}^{{commit}}")
        tip = tip_res.stdout.decode("utf-8", errors="replace").strip()
        if tip_res.returncode != 0 or not _FULL_SHA_RE.match(tip):
            return fail(f"UNKNOWN_OR_DETACHED_REF: integration branch {branch} does not resolve to a commit")
        if self._git("cat-file", "-e", f"{base_ref}^{{commit}}").returncode != 0:
            return fail(f"UNKNOWN_OR_DETACHED_REF: baseRef {base_ref} is not a commit in this repository")
        if self._git("merge-base", "--is-ancestor", base_ref, tip).returncode != 0:
            return fail("INTEGRATION_NOT_DESCENDANT_OF_BASE: integration tip does not contain baseRef")
        if self._git("merge-base", "--is-ancestor", base_ref, head_before).returncode != 0:
            return fail("BASE_REF_NOT_IN_AUTHORIZED_SNAPSHOT: baseRef is not contained in the authorized commit")

        head_now = self._root_head()
        if head_now != head_before:
            return fail(f"ROOT_HEAD_MOVED: root checkout moved {head_before} -> {head_now} (unreviewed merge?)")
        sym = self._git("symbolic-ref", "--quiet", "HEAD")
        root_branch = sym.stdout.decode("utf-8", errors="replace").strip()
        if sym.returncode != 0 or not root_branch.startswith("refs/heads/"):
            return fail("UNKNOWN_OR_DETACHED_REF: root checkout HEAD is detached")
        if root_branch == full_ref:
            return fail("ROOT_ON_INTEGRATION_BRANCH: root checkout must not be the integration branch")
        base_branch = repo.get("baseBranch")
        if base_branch is not None and f"refs/heads/{base_branch}" != root_branch:
            return fail(f"UNKNOWN_OR_DETACHED_REF: daemon baseBranch {base_branch!r} is not the root checkout branch")

        ns = self._git("diff", "--name-status", "-z", "--no-renames", base_ref, full_ref)
        if ns.returncode != 0:
            return fail("INDEPENDENT_DIFF_FAILED: git diff <baseRef> <integrationBranch> failed")
        fields = ns.stdout.split(b"\0")
        independent: List[str] = []
        for i in range(0, len(fields) - 1, 2):
            code = fields[i].decode("utf-8", errors="replace")
            path = fields[i + 1].decode("utf-8", errors="replace")
            if code not in {"A", "M", "D", "T"}:
                return fail(f"INDEPENDENT_DIFF_UNEXPECTED_STATUS: {code!r} for {path!r}")
            independent.append(path)
        independent_set = sorted(set(independent))

        diff_text = diff_info.get("diff")
        if not isinstance(diff_text, str):
            return fail("DAEMON_DIFF_MISSING: isolation/diff returned no unified diff text")
        daemon_paths, parse_errors = parse_unified_diff_paths(diff_text)
        if parse_errors:
            return fail(f"DAEMON_DIFF_UNPARSEABLE: {parse_errors}")
        unsafe = sorted(p for p in set(daemon_paths) | set(independent_set) if not is_safe_relative_path(p))
        if unsafe:
            return fail(f"MALICIOUS_PATH: unsafe path(s) in integration diff: {unsafe}", violations=unsafe)
        if daemon_paths != independent_set:
            independent_only = sorted(set(independent_set) - set(daemon_paths))
            daemon_only = sorted(set(daemon_paths) - set(independent_set))
            return fail(
                "Changed-files mismatch between daemon reviewDiff and independent git diff "
                f"<baseRef> <integrationBranch> for {stage}: independent_only={independent_only}, daemon_only={daemon_only}",
                mismatch={"independent_only": independent_only, "daemon_only": daemon_only},
            )

        root_dirty = self._get_working_tree_changed_files(ignore_daemon_state=True)
        if root_dirty:
            return fail(
                f"ROOT_WORKTREE_DIRTY: isolated run left changes in the root checkout: {root_dirty}",
                root_dirty=root_dirty,
            )
        scope_ok, violations = self.guard.audit_changed_files(stage, independent_set)
        if not scope_ok:
            return fail(f"Out-of-scope file changes for {stage}: {violations}", violations=violations)
        return {
            "ok": True,
            "changed_files": independent_set,
            "evidence": {
                "isolation": "isolated_worktree",
                "base_ref": base_ref,
                "integration_branch": branch,
                "integration_tip": tip,
                "root_head": head_now,
                "root_clean": True,
            },
        }

    # ------------------------------------------------------------------ daemon helpers
    def _best_effort_stop(
        self,
        *,
        reason: str,
        stage: str,
        transitions: List[Dict[str, Any]],
        success_to: str,
        success_gate: str = "POST /api/plans/{id}/stop",
    ) -> Tuple[bool, Optional[str]]:
        try:
            self.client.stop_execution(self.session_id, reason=reason)
        except (OSError, TimeoutError, http.client.HTTPException, RuntimeError, ValueError) as exc:
            transitions.append({"stage": stage, "to": "stop_failed", "gate": "POST /api/plans/{id}/stop"})
            return False, f"{type(exc).__name__}: {exc}"
        transitions.append({"stage": stage, "to": success_to, "gate": success_gate})
        return True, None

    def _probe_background_state(self, stage: str) -> str:
        """After a stop/timeout/error: is the dispatched work still alive? Never guesses.

        Returns ``not_running:<status>``, ``still_running:<status>`` or ``unknown_daemon_unreachable``.
        """
        deadline = time.monotonic() + self.liveness_probe_seconds
        while True:
            try:
                session = self.client.get_session(self.session_id, workspace=str(self.workspace))
            except (OSError, TimeoutError, http.client.HTTPException, RuntimeError, ValueError, PermissionError):
                return "unknown_daemon_unreachable"
            view = self._analyze_session(stage, session, phase="running")
            status = view["statuses"].get(stage) or "unknown"
            alive = view["busy"] or status in {"in_progress", "running", "starting"}
            if not view["is_real"] and status in {"queued", "pending", "ready"}:
                alive = True
            if not alive:
                return f"not_running:{status}"
            if time.monotonic() >= deadline:
                return f"still_running:{status}"
            time.sleep(self.poll_interval_seconds)

    HANDOFF_SETTLE_SECONDS = 10.0

    def _settle_isolated_repos(self, stage: str, transitions: List[Dict[str, Any]]) -> Optional[List[Any]]:
        """Bounded wait for ``run.handoff.repos`` when the daemon already serves an isolation diff.

        Ordewell 0.13.1 can report the task terminal and the run idle a moment before it publishes
        ``handoff.repos``. Only when the diff endpoint already answers do we re-read the session; any
        unsafe or unmappable view, or the deadline, returns None and the caller fails closed
        (ISOLATION_STATE_INCONSISTENT). A shared-root run (no isolation diff) returns None at once.
        """
        try:
            self.client.review_run_diff(self.session_id, workspace=str(self.workspace))
        except RuntimeError as exc:
            if NO_ISOLATED_RUN_MARKER in str(exc):
                return None
            raise
        started = time.monotonic()
        deadline = started + self.HANDOFF_SETTLE_SECONDS
        while time.monotonic() < deadline:
            time.sleep(self.poll_interval_seconds)
            session = self.client.get_session(self.session_id, workspace=str(self.workspace))
            view = self._analyze_session(stage, session, phase="running")
            if view["autoprog"] or view["structural"] or view["busy"]:
                return None
            if view["isolated_repos"]:
                transitions.append({"stage": stage, "to": "handoff_repos_settled",
                                    "gate": "GET /api/sessions/{id}",
                                    "waited_seconds": round(time.monotonic() - started, 3)})
                return view["isolated_repos"]
        return None

    def _unsafe_settings(self) -> List[str]:
        settings = self.client.get_settings(session_id=self.session_id, workspace=str(self.workspace))
        return evaluate_effective_settings(settings)

    def _record_metric(
        self,
        *,
        stage: str,
        outcome: str,
        wall_seconds: float,
        transitions: List[Dict[str, Any]],
        review_status: str,
        parent_accepted_commit: Optional[str],
        sandbox_verified: bool = False,
        token_usage: Optional[Dict[str, Any]] = None,
        cost_usd: Optional[float] = None,
    ) -> Dict[str, Any]:
        starter_sha = compute_tree_sha256(STARTER_DIR) if STARTER_DIR.is_dir() else "missing"
        prompt_path = PROMPTS_DIR / STAGE_PROMPTS[stage]
        prompt_sha = _sha256_file(prompt_path) if prompt_path.is_file() else "missing"
        record = build_v2_metric_record(
            system="ordewell",
            canonical=True,
            execution_mode=self.execution_mode,
            model_calls=0,
            run_id=self.session_id,
            stage=stage,
            task_key=stage,
            starter_tree_sha256=starter_sha,
            prompt_sha256=prompt_sha,
            agent_cli="ordewell",
            agent_cli_version=PINNED_ORDEWELL_VERSION,
            model=None,
            wall_clock_seconds=round(wall_seconds, 4),
            agent_active_seconds=round(wall_seconds, 4),
            human_decisions_count=0,
            retries_count=0,
            sandbox_verified=sandbox_verified,
            publish_authorized=False,
            verifier_report_summary={"status": outcome},
            evidence_status=outcome,
            token_usage=token_usage,
            cost_usd=cost_usd,
            stage_transitions=transitions,
            review_status=review_status,
            parent_accepted_commit=parent_accepted_commit,
        )
        if self.metrics_path is not None:
            append_v2_metric(self.metrics_path, record)
        return record

    # ------------------------------------------------------------------ bounded stage
    def execute_bounded_stage(
        self,
        stage: str,
        *,
        goal: str,
        parent_accepted_commit: Optional[str] = None,
        sandbox_worker_cmd: Optional[Sequence[str]] = None,
        extra_ro_dirs: Sequence[Path] = (),
    ) -> Dict[str, Any]:
        with self.guard.exclusive_lock():
            started = time.monotonic()
            transitions: List[Dict[str, Any]] = []
            command_dispatched = False
            sandbox_verified = False
            lease: Optional[str] = None

            def _blocked_result(
                *,
                overall_status: str,
                stop_issued: bool,
                stop_error: Optional[str],
                reason: str,
                extra: Optional[Dict[str, Any]] = None,
            ) -> Dict[str, Any]:
                if lease is not None:
                    # Dispatch may have happened: the one-shot authorization stays consumed.
                    self.guard.fail_stage_execution(stage, lease, reason=reason)
                self._record_metric(
                    stage=stage,
                    outcome=overall_status,
                    wall_seconds=time.monotonic() - started,
                    transitions=transitions,
                    review_status="blocked",
                    parent_accepted_commit=parent_accepted_commit,
                    sandbox_verified=sandbox_verified,
                )
                payload: Dict[str, Any] = {
                    "schema_version": 2,
                    "system": "ordewell",
                    "stage": stage,
                    "overall_status": overall_status,
                    "exit_code": 1,
                    "stop_issued": stop_issued,
                    "command_dispatched": command_dispatched,
                    "reason": reason,
                    "stage_transitions": transitions,
                }
                if stop_error is not None:
                    payload["stop_error"] = stop_error
                if extra:
                    payload.update(extra)
                return payload

            try:
                head_before = self._root_head()
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                transitions.append({"stage": stage, "to": "blocked_gate", "gate": "git rev-parse HEAD"})
                return _blocked_result(
                    overall_status="BLOCKED", stop_issued=False, stop_error=None, reason=f"BLOCKED: {exc}"
                )
            gate_ctx: Dict[str, Any] = {
                "workspace": self.workspace,
                "session_id": self.session_id,
                "head_commit": head_before,
            }
            allowed, gate_msg = self.guard.verify_can_enter_stage(stage, **gate_ctx)
            if not allowed:
                transitions.append({"stage": stage, "to": "blocked_gate", "gate": "StageGateGuard"})
                return _blocked_result(overall_status="BLOCKED", stop_issued=False, stop_error=None, reason=gate_msg)

            try:
                if self.skip_generate_when_loaded:
                    load_res = self.client.load_session(self.session_id, workspace=str(self.workspace))
                    transitions.append({"stage": stage, "to": "session_loaded", "gate": "POST /api/sessions/{id}/load"})
                    pre_session = self.client.get_session(self.session_id, workspace=str(self.workspace))
                    if "run" not in pre_session and isinstance(load_res.get("run"), dict):
                        pre_session = {**pre_session, "run": load_res["run"]}
                else:
                    self.client.generate_plan(self.session_id, goal=goal, workspace=str(self.workspace), stage=stage)
                    transitions.append({"stage": stage, "to": "plan_generated", "gate": "POST /api/plans/{id}/generate"})
                    pre_session = self.client.get_session(self.session_id, workspace=str(self.workspace))

                pre_view = self._analyze_session(stage, pre_session, phase="pre")
                is_real = bool(pre_view["is_real"])
                pre_autoprog: List[str] = list(pre_view["autoprog"])
                pre_structural: List[str] = list(pre_view["structural"])
                if is_real:
                    # Effective daemon settings (env overrides + open session) must be conservative.
                    unsafe = self._unsafe_settings()
                    transitions.append({"stage": stage, "to": "effective_settings_read", "gate": "GET /api/settings"})
                    pre_autoprog.extend(f"settings:{item}" for item in unsafe)
                if pre_autoprog or pre_structural:
                    all_pre = [*pre_autoprog, *pre_structural]
                    stop_ok, stop_err = self._best_effort_stop(
                        reason=f"Blocked unheld or unmappable tasks before {stage} dispatch: {all_pre}",
                        stage=stage,
                        transitions=transitions,
                        success_to="stop_issued_preflight",
                    )
                    status = "BLOCKED_UNSAFE_AUTOPROGRESSION" if pre_autoprog else "BLOCKED"
                    return _blocked_result(
                        overall_status=status,
                        stop_issued=stop_ok,
                        stop_error=stop_err,
                        reason=(
                            f"{status}: preflight session task check failed before {stage}: {all_pre}"
                        ),
                    )

                # Atomically verify + consume the one-shot authorization right before dispatch.
                begun, begin_msg, lease = self.guard.begin_stage_execution(
                    stage, require_bound_context=is_real, **gate_ctx
                )
                if not begun:
                    transitions.append({"stage": stage, "to": "blocked_gate", "gate": "StageGateGuard"})
                    return _blocked_result(
                        overall_status="BLOCKED", stop_issued=False, stop_error=None, reason=begin_msg
                    )

                # Dispatch ONLY the single-task run_task command (the client refuses everything else).
                target_ref = pre_view["task_ids"].get(stage) or stage
                command_dispatched = True
                cmd_res = self.client.execute_command(
                    self.session_id,
                    command="run_task",
                    workspace=str(self.workspace),
                    task_ref=target_ref,
                )
                transitions.append(
                    {"stage": stage, "to": "run_task_dispatched", "gate": "POST /api/plans/{id}/execute-command"}
                )

                # Execute bounded worker inside bwrap if supplied (e.g., sandboxed codex/claude mock runner).
                if sandbox_worker_cmd is not None:
                    bwrap_cmd = self.stage_runner._build_bwrap_command(sandbox_worker_cmd, extra_ro_dirs=extra_ro_dirs)
                    rc, out, err, timed_out = _run_sandboxed_process(bwrap_cmd, timeout_seconds=self.timeout_seconds)
                    if timed_out or rc != 0:
                        stop_ok, stop_err = self._best_effort_stop(
                            reason=f"{stage} sandbox worker failed rc={rc}",
                            stage=stage,
                            transitions=transitions,
                            success_to="sandbox_failed_stop",
                            success_gate="bwrap_wrapper.sh",
                        )
                        return _blocked_result(
                            overall_status="BLOCKED",
                            stop_issued=stop_ok,
                            stop_error=stop_err,
                            reason=f"Sandboxed worker failed (timed_out={timed_out}, rc={rc}): {(err or out).strip()[:200]}",
                        )
                    sandbox_verified = True
                    transitions.append({"stage": stage, "to": "sandbox_completed", "gate": "bwrap_wrapper.sh"})

                # run_task returned on spawn only: poll until the task is terminal AND the run is quiescent.
                poll_deadline = time.monotonic() + self.timeout_seconds
                while True:
                    post_session = self.client.get_session(self.session_id, workspace=str(self.workspace))
                    post_view = self._analyze_session(stage, post_session, phase="running")
                    if post_view["autoprog"] or post_view["structural"]:
                        all_post = [*post_view["autoprog"], *post_view["structural"]]
                        stop_ok, stop_err = self._best_effort_stop(
                            reason=f"Intercepted unauthorized or unmappable tasks after {stage}: {all_post}",
                            stage=stage,
                            transitions=transitions,
                            success_to="auto_progression_stopped",
                        )
                        status = "BLOCKED_UNSAFE_AUTOPROGRESSION" if post_view["autoprog"] else "BLOCKED"
                        return _blocked_result(
                            overall_status=status,
                            stop_issued=stop_ok,
                            stop_error=stop_err,
                            reason=(
                                f"{status}: daemon session task check failed after {stage} ({all_post}); "
                                "POST /api/plans/{id}/stop attempted."
                            ),
                        )
                    task_status = post_view["statuses"].get(stage) or "unknown"
                    if task_status in self.TERMINAL_SUCCESS_STATUSES:
                        verdict = post_view["verdicts"].get(stage)
                        if isinstance(verdict, dict) and verdict.get("outcome") != "pass":
                            stop_ok, stop_err = self._best_effort_stop(
                                reason=f"{stage} verdict is not pass",
                                stage=stage,
                                transitions=transitions,
                                success_to="terminal_failure_stop",
                            )
                            return _blocked_result(
                                overall_status="BLOCKED",
                                stop_issued=stop_ok,
                                stop_error=stop_err,
                                reason=f"Stage {stage} completed with non-pass verdict: {verdict.get('outcome')!r}",
                                extra={"task_status": task_status, "background_state": self._probe_background_state(stage)},
                            )
                        if not post_view["busy"]:
                            break
                    elif task_status not in self.IN_PROGRESS_STATUSES:
                        stop_ok, stop_err = self._best_effort_stop(
                            reason=f"{stage} reached non-success status {task_status}",
                            stage=stage,
                            transitions=transitions,
                            success_to="terminal_failure_stop",
                        )
                        return _blocked_result(
                            overall_status="BLOCKED",
                            stop_issued=stop_ok,
                            stop_error=stop_err,
                            reason=(
                                f"Stage {stage} task reached non-success terminal or unknown status "
                                f"'{task_status}' (fail-closed)"
                            ),
                            extra={"task_status": task_status, "background_state": self._probe_background_state(stage)},
                        )
                    if time.monotonic() >= poll_deadline:
                        stop_ok, stop_err = self._best_effort_stop(
                            reason=f"{stage} did not reach a terminal state within {self.timeout_seconds}s",
                            stage=stage,
                            transitions=transitions,
                            success_to="timeout_stop_issued",
                        )
                        return _blocked_result(
                            overall_status="BLOCKED",
                            stop_issued=stop_ok,
                            stop_error=stop_err,
                            reason=(
                                f"Timed out after {self.timeout_seconds}s waiting for {stage} terminal state "
                                f"(last status '{task_status}'); best-effort stop attempted"
                            ),
                            extra={
                                "timed_out": True,
                                "task_status": task_status,
                                "background_state": self._probe_background_state(stage),
                            },
                        )
                    time.sleep(self.poll_interval_seconds)
                transitions.append({"stage": stage, "to": "terminal_state_confirmed", "gate": "GET /api/sessions/{id}"})

                if is_real:
                    unsafe_after = self._unsafe_settings()
                    if unsafe_after:
                        stop_ok, stop_err = self._best_effort_stop(
                            reason=f"Unsafe effective settings after {stage}: {unsafe_after}",
                            stage=stage,
                            transitions=transitions,
                            success_to="auto_progression_stopped",
                        )
                        return _blocked_result(
                            overall_status="BLOCKED_UNSAFE_AUTOPROGRESSION",
                            stop_issued=stop_ok,
                            stop_error=stop_err,
                            reason=(
                                "BLOCKED_UNSAFE_AUTOPROGRESSION: daemon effective settings changed to unsafe "
                                f"values during {stage}: {unsafe_after}"
                            ),
                        )

                evidence: Dict[str, Any]
                failure: Optional[Dict[str, Any]] = None
                isolated_repos = post_view["isolated_repos"]
                if is_real and not isolated_repos:
                    isolated_repos = self._settle_isolated_repos(stage, transitions)
                if is_real and isolated_repos:
                    diff_info = self.client.review_run_diff(self.session_id, workspace=str(self.workspace))
                    outcome = self._verify_integration_diff(stage, isolated_repos, diff_info, head_before)
                    if outcome["ok"]:
                        changed_files = list(outcome["changed_files"])
                        evidence = dict(outcome["evidence"])
                    else:
                        failure = outcome
                        changed_files, evidence = [], {}
                elif is_real:
                    try:
                        self.client.review_run_diff(self.session_id, workspace=str(self.workspace))
                        failure = {
                            "ok": False,
                            "reason": "ISOLATION_STATE_INCONSISTENT: daemon serves an isolation diff but the session "
                            "reports no isolated run (handoff.repos)",
                            "extra": {},
                        }
                    except RuntimeError as diff_exc:
                        if NO_ISOLATED_RUN_MARKER not in str(diff_exc):
                            raise
                        if not self.allow_no_isolation_diff:
                            failure = {
                                "ok": False,
                                "reason": "NO_ISOLATED_RUN: the run shared the root checkout and shared-root "
                                "execution was not explicitly allowed (allow_no_isolation_diff)",
                                "extra": {},
                            }
                    changed_files = self._get_working_tree_changed_files(ignore_daemon_state=True)
                    evidence = {"isolation": "shared_root", "root_head": head_before}
                    if failure is None:
                        head_now = self._root_head()
                        scope_ok, scope_violations = self.guard.audit_changed_files(stage, changed_files)
                        if head_now != head_before:
                            failure = {
                                "ok": False,
                                "reason": f"ROOT_HEAD_MOVED: root checkout moved {head_before} -> {head_now}",
                                "extra": {},
                            }
                        elif not scope_ok:
                            failure = {
                                "ok": False,
                                "reason": f"Out-of-scope file changes for {stage}: {scope_violations}",
                                "extra": {"violations": scope_violations},
                            }
                else:
                    # Legacy mock schema: explicit changed_files list cross-checked against the root checkout.
                    diff_info = self.client.review_run_diff(self.session_id, workspace=str(self.workspace))
                    daemon_changed = self._parse_changed_files_from_diff(diff_info, cmd_res)
                    disk_changed = self._get_working_tree_changed_files()
                    changed_files = disk_changed
                    evidence = {"isolation": "mock_shared_root", "root_head": head_before}
                    combined_changed = sorted(set(daemon_changed) | set(disk_changed))
                    scope_ok, scope_violations = self.guard.audit_changed_files(stage, combined_changed)
                    if not scope_ok:
                        failure = {
                            "ok": False,
                            "reason": f"Out-of-scope file changes for {stage}: {scope_violations}",
                            "extra": {"violations": scope_violations},
                        }
                    elif set(disk_changed) != set(daemon_changed):
                        disk_only = sorted(set(disk_changed) - set(daemon_changed))
                        daemon_only = sorted(set(daemon_changed) - set(disk_changed))
                        failure = {
                            "ok": False,
                            "reason": (
                                f"Changed-files mismatch between daemon diff and working tree git status for {stage}: "
                                f"disk_only={disk_only}, daemon_only={daemon_only}"
                            ),
                            "extra": {"mismatch": {"disk_only": disk_only, "daemon_only": daemon_only}},
                        }

                if failure is not None:
                    stop_ok, stop_err = self._best_effort_stop(
                        reason=f"Diff/scope verification failed for {stage}: {str(failure['reason'])[:160]}",
                        stage=stage,
                        transitions=transitions,
                        success_to="diff_verification_stopped",
                        success_gate="git diff / StageGateGuard.audit_changed_files",
                    )
                    return _blocked_result(
                        overall_status="BLOCKED",
                        stop_issued=stop_ok,
                        stop_error=stop_err,
                        reason=str(failure["reason"]),
                        extra=dict(failure.get("extra") or {}),
                    )

                evidence["changed_files"] = list(changed_files)
                self.guard.complete_stage_pending_review(stage, str(lease), evidence=evidence)
                lease = None

            except (
                OSError,
                TimeoutError,
                http.client.HTTPException,
                RuntimeError,
                ValueError,
                PermissionError,
                subprocess.SubprocessError,
            ) as exc:
                transitions.append({"stage": stage, "to": "daemon_boundary_error", "gate": "OrdewellDaemonClient"})
                stop_ok = False
                stop_err: Optional[str] = None
                extra_err: Dict[str, Any] = {}
                if command_dispatched:
                    stop_ok, stop_err = self._best_effort_stop(
                        reason=f"Aborting {stage} after daemon boundary error: {type(exc).__name__}",
                        stage=stage,
                        transitions=transitions,
                        success_to="error_stop_issued",
                    )
                    # Do not guess: report whether the spawned work is provably gone, alive, or unknown.
                    extra_err["background_state"] = self._probe_background_state(stage)
                return _blocked_result(
                    overall_status="BLOCKED",
                    stop_issued=stop_ok,
                    stop_error=stop_err,
                    reason=f"Daemon boundary error during {stage}: {type(exc).__name__}: {exc}",
                    extra=extra_err,
                )

            transitions.append({"stage": stage, "to": "pending_operator_review", "gate": "GET /api/plans/{id}/isolation/diff"})
            metric = self._record_metric(
                stage=stage,
                outcome="PASS_PENDING_REVIEW",
                wall_seconds=time.monotonic() - started,
                transitions=transitions,
                review_status="pending",
                parent_accepted_commit=parent_accepted_commit,
                sandbox_verified=sandbox_verified,
                token_usage=post_session.get("token_usage"),
                cost_usd=post_session.get("cost_usd"),
            )
            return {
                "schema_version": 2,
                "system": "ordewell",
                "stage": stage,
                "overall_status": "PASS_PENDING_REVIEW",
                "exit_code": 0,
                "stop_issued": False,
                "command_dispatched": True,
                "review_status": "pending",
                "auto_merged": False,
                "changed_files": changed_files,
                "isolation": evidence.get("isolation"),
                "evidence": evidence,
                "parent_accepted_commit": parent_accepted_commit,
                "stage_transitions": transitions,
                "metric": metric,
            }


def ordewell_env_contract() -> Dict[str, str]:
    """Conservative Ordewell v0.13.1 environment (parsers verified in @ordewell/core@0.13.1).

    * ``ORDEWELL_AUTONOMOUS_MODE=false`` -> parseAutonomyFlag() == false: Guarded, and as an
      environment override it wins over anything stored in settings.json.
    * ``ORDEWELL_APPROVAL_MODE=deny`` -> parseApprovalModeSetting() == "deny": nothing outside the
      allowlist is ever auto-approved (the previous "auto" resolved to deny-or-ask by autonomy).
    """
    return {
        "ORDEWELL_WEB_READ_BUDGET": "0",
        "ORDEWELL_AUTONOMOUS_MODE": "false",
        "ORDEWELL_APPROVAL_MODE": "deny",
    }


def _is_unix_socket(path_str: str) -> bool:
    if not path_str:
        return False
    p = Path(path_str)
    if not p.exists():
        return False
    try:
        return stat.S_ISSOCK(p.stat().st_mode)
    except OSError:
        return False


def run_preflight(
    *,
    git_bin: Optional[str] = None,
    ordewell_bin: Optional[str] = None,
    require_live_env: bool = True,
    expected_starter_sha256: Optional[str] = None,
    timeout_seconds: float = 120.0,
    safe_stage_hook_verified: bool = False,
) -> Dict[str, Any]:
    """Fail-closed preflight for Ordewell v0.13.1."""
    checks: List[Dict[str, Any]] = []

    def add(cid: str, status: str, detail: str) -> None:
        checks.append({"id": cid, "status": status, "detail": detail})

    try:
        validated_timeout = _validate_timeout_seconds(timeout_seconds)
        add("runtime_timeout", "PASS", f"timeout={validated_timeout}s")
    except ValueError as exc:
        add("runtime_timeout", "BLOCKED", str(exc))

    # 1. Git >= 2.38 requirement (GitWorktreeIsolation.ts:154-155)
    resolved_git = git_bin or shutil.which("git")
    if not resolved_git:
        add("git_min_2_38", "BLOCKED", "git executable not found")
    else:
        res = subprocess.run([resolved_git, "--version"], capture_output=True, text=True, timeout=5)
        parsed = parse_git_version(res.stdout)
        if res.returncode != 0 or parsed is None:
            add("git_min_2_38", "BLOCKED", f"Could not parse git version: {res.stdout.strip()}")
        elif (parsed[0], parsed[1]) < MINIMUM_GIT_VERSION:
            add(
                "git_min_2_38",
                "BLOCKED",
                f"Ordewell requires git >= 2.38 for merge-tree --write-tree; found {parsed[0]}.{parsed[1]}.{parsed[2]}",
            )
        else:
            add("git_min_2_38", "PASS", f"git {parsed[0]}.{parsed[1]}.{parsed[2]}")

    # 2. Exact Pinned @ordewell/cli == 0.13.1
    resolved_ordewell = ordewell_bin or shutil.which("ordewell")
    if not resolved_ordewell:
        add(
            "ordewell_cli_0_13_1",
            "BLOCKED",
            f"@ordewell/cli@{PINNED_ORDEWELL_VERSION} executable not found in PATH",
        )
    else:
        res = subprocess.run([resolved_ordewell, "--version"], capture_output=True, text=True, timeout=5)
        out = (res.stdout or res.stderr).strip()
        if res.returncode == 0 and is_exact_ordewell_version(out, PINNED_ORDEWELL_VERSION):
            add("ordewell_cli_0_13_1", "PASS", out)
        else:
            add(
                "ordewell_cli_0_13_1",
                "BLOCKED",
                f"Expected exact Ordewell {PINNED_ORDEWELL_VERSION}, got rc={res.returncode} out={out!r}",
            )

    # 3. Bubblewrap sandbox + wrapper + allowlist proxy
    bwrap_bin = shutil.which("bwrap")
    if bwrap_bin and WRAPPER_PATH.is_file() and os.access(WRAPPER_PATH, os.X_OK):
        add("bwrap_sandbox", "PASS", f"{bwrap_bin} + {WRAPPER_PATH.name}")
    else:
        add("bwrap_sandbox", "BLOCKED", "bwrap binary or executable bwrap_wrapper.sh missing")

    if PROXY_PATH.is_file():
        add("allowlist_proxy", "PASS", PROXY_PATH.name)
    else:
        add("allowlist_proxy", "BLOCKED", f"Missing {PROXY_PATH}")

    # 4. Starter & frozen prompts integrity
    if not STARTER_DIR.is_dir():
        add("starter_tree_sha256", "BLOCKED", f"Starter missing: {STARTER_DIR}")
    else:
        actual_starter_sha = compute_tree_sha256(STARTER_DIR)
        expected = expected_starter_sha256
        if expected is None and MANIFEST_PATH.is_file():
            manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
            expected = (
                manifest.get("v2_benchmark", {})
                .get("starter", {})
                .get("tree_sha256")
            )
        if expected and actual_starter_sha != expected:
            add(
                "starter_tree_sha256",
                "BLOCKED",
                f"Starter SHA256 mismatch: expected {expected}, got {actual_starter_sha}",
            )
        else:
            add("starter_tree_sha256", "PASS", actual_starter_sha)

    manifest_prompts: Dict[str, Any] = {}
    if MANIFEST_PATH.is_file():
        manifest_prompts = (
            json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
            .get("v2_benchmark", {})
            .get("prompts", {})
        )
    for key, fname in (
        ("task1", "task1-domain-concurrency.md"),
        ("task2", "task2-http-api.md"),
        ("task3", "task3-integration-readme.md"),
    ):
        path = PROMPTS_DIR / fname
        if not path.is_file():
            add(f"prompt_{key}", "BLOCKED", f"Missing prompt: {fname}")
            continue
        digest = _sha256_file(path)
        exp_digest = manifest_prompts.get(key, {}).get("sha256")
        if exp_digest and digest != exp_digest:
            add(f"prompt_{key}", "BLOCKED", f"SHA256 mismatch for {fname}")
        else:
            add(f"prompt_{key}", "PASS", digest)

    # 5. Live auth, wired egress socket, and Ordewell TaskOrchestrator hook status
    if require_live_env:
        auth_file_env = os.environ.get("ORDEWELL_BENCHMARK_AUTH_FILE", "").strip()
        openai_key_env = os.environ.get("OPENAI_API_KEY", "").strip()
        if auth_file_env:
            a_ok, _, a_msg = validate_isolated_auth_file(auth_file_env)
            if a_ok:
                add("auth_env", "PASS", "ORDEWELL_BENCHMARK_AUTH_FILE verified")
            else:
                add("auth_env", "BLOCKED", f"ORDEWELL_BENCHMARK_AUTH_FILE invalid: {a_msg}")
        elif openai_key_env:
            add(
                "auth_env",
                "BLOCKED",
                "OPENAI_API_KEY alone is insufficient under bwrap --clearenv; set ORDEWELL_BENCHMARK_AUTH_FILE",
            )
        else:
            add(
                "auth_env",
                "BLOCKED",
                "Missing isolated Ordewell agent auth (set ORDEWELL_BENCHMARK_AUTH_FILE)",
            )

        claude_auth_env = os.environ.get("ORDEWELL_BENCHMARK_CLAUDE_AUTH_FILE", "").strip()
        anthropic_key_env = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if claude_auth_env:
            c_ok, _, c_msg = validate_isolated_auth_file(claude_auth_env)
            if c_ok:
                add("claude_auth_env", "PASS", "ORDEWELL_BENCHMARK_CLAUDE_AUTH_FILE verified")
            else:
                add("claude_auth_env", "BLOCKED", f"ORDEWELL_BENCHMARK_CLAUDE_AUTH_FILE invalid: {c_msg}")
        elif anthropic_key_env:
            add(
                "claude_auth_env",
                "BLOCKED",
                "ANTHROPIC_API_KEY alone is insufficient under bwrap --clearenv; set ORDEWELL_BENCHMARK_CLAUDE_AUTH_FILE",
            )
        else:
            add(
                "claude_auth_env",
                "BLOCKED",
                "Missing isolated Task 2 Claude auth (set ORDEWELL_BENCHMARK_CLAUDE_AUTH_FILE)",
            )

        egress_sock_env = os.environ.get("ORDEWELL_BENCHMARK_EGRESS_SOCK", "").strip()
        if _is_unix_socket(egress_sock_env):
            add("egress_wiring", "PASS", "ORDEWELL_BENCHMARK_EGRESS_SOCK verified")
        else:
            add(
                "egress_wiring",
                "BLOCKED",
                "BLOCKED_EGRESS_NOT_WIRED: set ORDEWELL_BENCHMARK_EGRESS_SOCK to active allowlist_proxy AF_UNIX socket",
            )

        # The hook is BLOCKED unless a caller proves daemon-side enforcement; nothing in this
        # repository can do that for @ordewell/web@0.13.1, so the default is fail-closed.
        if safe_stage_hook_verified:
            add(
                "ordewell_orchestrator_hook",
                "PASS",
                "Caller asserted an upstream-verified per-task review hook (not established by this repository)",
            )
        else:
            add(
                "ordewell_orchestrator_hook",
                "BLOCKED",
                (
                    "BLOCKED_UNSAFE_AUTOPROGRESSION: @ordewell/web@0.13.1 has no daemon-side per-task review "
                    "hook; the StageGateGuard is driver-side only and any client holding the daemon bearer "
                    "token (CLI/UI/agent child) can start Task 2 directly. Model-free script/HTTP evidence is "
                    "reported separately as REAL_DAEMON_SCRIPT_SMOKE_VERIFIED."
                ),
            )

    blocked = any(item["status"] != "PASS" for item in checks)
    return {
        "schema_version": 2,
        "system": "ordewell",
        "pinned_version": PINNED_ORDEWELL_VERSION,
        "pinned_tag_commit": PINNED_ORDEWELL_TAG_COMMIT,
        "contract_endpoints": list(ORDEWELL_V0131_CONTRACT["daemon_endpoints"].values()),
        "mode": "preflight",
        "overall_status": "BLOCKED" if blocked else "READY",
        "exit_code": 1 if blocked else 0,
        "checks": checks,
    }


def execute_dry_run() -> Dict[str, Any]:
    """Model-free dry-run validating sandbox isolation + external StageGateGuard only."""
    if not shutil.which("bwrap") or not WRAPPER_PATH.is_file():
        return {
            "schema_version": 2,
            "system": "ordewell",
            "mode": "dry_run",
            "overall_status": "BLOCKED",
            "exit_code": 1,
            "live_integration_status": "BLOCKED_NOT_INTEGRATED",
            "reason": "bwrap or bwrap_wrapper.sh missing",
        }

    with tempfile.TemporaryDirectory(prefix="ordewell-v2-dryrun-") as tmp:
        root = Path(tmp).resolve()
        ws = root / "workspace"
        shutil.copytree(STARTER_DIR, ws)

        runtime_ro_args = build_ro_dir_args(collect_runtime_ro_dirs([sys.executable], ws))
        probe = subprocess.run(
            [
                str(WRAPPER_PATH),
                "--workspace",
                str(ws),
                *runtime_ro_args,
                "--",
                sys.executable,
                "-B",
                "-c",
                (
                    "import os, pathlib; "
                    "assert not os.path.exists(os.path.expanduser('~/.ssh')); "
                    "p = pathlib.Path('/workspace/.ordewell_dryrun_probe'); "
                    "p.write_text('ok'); p.unlink(); "
                    "print('ORDEWELL_BWRAP_OK')"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        if probe.returncode != 0 or "ORDEWELL_BWRAP_OK" not in probe.stdout:
            return {
                "schema_version": 2,
                "system": "ordewell",
                "mode": "dry_run",
                "overall_status": "FAIL",
                "exit_code": 1,
                "live_integration_status": "BLOCKED_NOT_INTEGRATED",
                "stderr": probe.stderr,
            }

        guard = StageGateGuard(root / "stage_gate.json")
        guard.authorize_stage(
            stage="task1",
            operator_token="dry-run-operator-token",
            base_commit="starter-v2",
        )
        t1_ok, _ = guard.verify_can_enter_stage("task1")
        t2_ok, t2_msg = guard.verify_can_enter_stage("task2")
        scope_ok, _ = guard.audit_changed_files("task1", ["stock_reserve/models.py", "tests/test_models.py"])
        scope_leak_ok, leak_files = guard.audit_changed_files(
            "task1",
            ["stock_reserve/models.py", "stock_reserve/server.py"],
        )
        assert t1_ok and (not t2_ok) and "BLOCKED" in t2_msg
        assert scope_ok and (not scope_leak_ok) and leak_files == ["stock_reserve/server.py"]

        return {
            "schema_version": 2,
            "system": "ordewell",
            "pinned_version": PINNED_ORDEWELL_VERSION,
            "pinned_tag_commit": PINNED_ORDEWELL_TAG_COMMIT,
            "mode": "dry_run",
            "overall_status": "ORDEWELL_DRY_RUN_PASS",
            "exit_code": 0,
            "model_calls": 0,
            "daemon_calls": 0,
            "live_integration_status": "BLOCKED_NOT_INTEGRATED",
            "live_orchestrator_wired": False,
            "task2_orchestration_hook_status": "BLOCKED_EXTERNAL_GUARD_ONLY",
            "note": (
                "Offline dry-run verifies bwrap + external StageGateGuard only; live Ordewell "
                "TaskOrchestrator/StructuredRunner/codex app-server integration is BLOCKED_NOT_INTEGRATED."
            ),
            "env_contract": ordewell_env_contract(),
            "canonical_commands": [
                "ordewell plan --goal <single_authorized_stage_goal> --no-chat --yes",
                "ordewell approve",
                "ordewell run",
                "ordewell handoff review",
                "ordewell handoff merge",
            ],
            "stage_gate_guard": {
                "task1_authorized": t1_ok,
                "task2_auto_start_blocked": not t2_ok,
                "task2_block_reason": t2_msg,
                "scope_leak_detected": leak_files,
            },
        }


def execute_live_run(
    *,
    confirm_live: bool = False,
    git_bin: Optional[str] = None,
    ordewell_bin: Optional[str] = None,
    expected_starter_sha256: Optional[str] = None,
    timeout_seconds: float = 120.0,
    safe_stage_hook_verified: bool = False,
) -> Dict[str, Any]:
    """Double-locked live entrypoint requiring --confirm-live, verified safe stage hook, and READY preflight."""
    if not confirm_live:
        return {
            "schema_version": 2,
            "system": "ordewell",
            "pinned_version": PINNED_ORDEWELL_VERSION,
            "mode": "live_run",
            "overall_status": "BLOCKED_LIVE_CONFIRMATION_REQUIRED",
            "exit_code": 1,
            "model_calls": 0,
            "daemon_calls": 0,
            "reason": (
                "Live Ordewell benchmark execution is double-locked: pass --confirm-live together with "
                "a verified per-task review/stop hook (BLOCKED_UNSAFE_AUTOPROGRESSION otherwise)."
            ),
        }

    preflight = run_preflight(
        git_bin=git_bin,
        ordewell_bin=ordewell_bin,
        require_live_env=True,
        expected_starter_sha256=expected_starter_sha256,
        timeout_seconds=timeout_seconds,
        safe_stage_hook_verified=safe_stage_hook_verified,
    )
    if not safe_stage_hook_verified:
        return {
            "schema_version": 2,
            "system": "ordewell",
            "pinned_version": PINNED_ORDEWELL_VERSION,
            "mode": "live_run",
            "overall_status": "BLOCKED_UNSAFE_AUTOPROGRESSION",
            "exit_code": 1,
            "model_calls": 0,
            "daemon_calls": 0,
            "preflight": preflight,
            "reason": (
                "BLOCKED_UNSAFE_AUTOPROGRESSION (BLOCKED_NOT_INTEGRATED): @ordewell/web@0.13.1 cannot hold "
                "Task 2 for operator review by itself (supervisor act, autorun, run_plan/approve_review and any "
                "direct token-holding client can advance it); live run stays disabled until an upstream-verified "
                "daemon-side per-task hook is explicitly confirmed."
            ),
        }

    if preflight["overall_status"] != "READY":
        return {
            "schema_version": 2,
            "system": "ordewell",
            "pinned_version": PINNED_ORDEWELL_VERSION,
            "mode": "live_run",
            "overall_status": "BLOCKED",
            "exit_code": 1,
            "model_calls": 0,
            "daemon_calls": 0,
            "preflight": preflight,
            "reason": "Ordewell live preflight failed",
        }

    return {
        "schema_version": 2,
        "system": "ordewell",
        "pinned_version": PINNED_ORDEWELL_VERSION,
        "mode": "live_run",
        "overall_status": "BLOCKED_LIVE_NOT_ENABLED",
        "exit_code": 1,
        "model_calls": 0,
        "daemon_calls": 0,
        "preflight": preflight,
        "reason": "Ordewell live execution requires an active daemon harness and explicit live phase approval.",
    }


def _find_free_loopback_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


AGENT_CLI_NAMES = ("codex", "claude", "opencode", "gemini")


def verify_pinned_ordewell_artifacts(web_server_main: Optional[Path], core_index_js: Optional[Path]) -> Dict[str, Any]:
    """Check explicit @ordewell/{web,core} artifacts against the pinned 0.13.1 SHA256 + package versions."""
    out: Dict[str, Any] = {"ok": False, "web_server_main": None, "core_index_js": None, "problems": []}
    problems: List[str] = out["problems"]
    for label, path, pinned in (
        ("web_server_main", web_server_main, PINNED_WEB_MAIN_SHA256),
        ("core_index_js", core_index_js, PINNED_CORE_INDEX_SHA256),
    ):
        if path is None:
            problems.append(f"{label}: not provided explicitly")
            continue
        resolved = Path(path)
        if not resolved.is_file():
            problems.append(f"{label}: missing file")
            continue
        digest = _sha256_file(resolved)
        version = None
        # dist/server/main.js -> package root is 3 levels up; dist/index.js -> 2 levels up.
        for parent in list(resolved.parents)[:4]:
            pkg = parent / "package.json"
            if pkg.is_file():
                try:
                    version = json.loads(pkg.read_text(encoding="utf-8")).get("version")
                except (OSError, ValueError):
                    version = None
                break
        out[label] = {"sha256": digest, "package_version": version}
        if digest != pinned:
            problems.append(f"{label}: sha256 {digest} != pinned {pinned}")
        if version != PINNED_ORDEWELL_VERSION:
            problems.append(f"{label}: package version {version!r} != {PINNED_ORDEWELL_VERSION}")
    out["ok"] = not problems
    return out


class IsolatedOrdewellDaemon:
    """Launch a real @ordewell/web@0.13.1 daemon inside a benchmark-controlled, conservative sandbox.

    * Private ``HOME`` (0700) + explicit ``ORDEWELL_SETTINGS_PATH`` inside it: the host ``~/.ordewell``
      (settings, tokens, sessions) is never read or written.
    * Settings are pre-seeded *and* PATCHed to supervisor off / autorun off / merge-at-gates off, with
      ``ORDEWELL_AUTONOMOUS_MODE=false`` (Guarded, overrides any file) and ``ORDEWELL_APPROVAL_MODE=deny``.
    * ``PATH`` starts with a private directory holding a node symlink and fail-closed stubs named
      ``codex`` / ``claude`` / ``opencode`` / ``gemini``. The daemon resolves runners by name through an
      *augmented* PATH (login shell + well-known bin dirs), so merely omitting directories is not
      enough: the stubs shadow any real agent CLI, exit 127 and log each invocation. No model call is
      possible through this daemon.
    * The bearer token is memory-only: it is read once from the freshly minted 0600 token file, which
      is then unlinked. The daemon keeps authenticating from memory; later children, the Ordewell
      CLI and any other process can no longer read a token file. The token is never placed in an
      environment variable, argv or log.

    What this does NOT provide: an unsandboxed daemon child (a non read-only ``type: script`` task, or a
    runner CLI started outside a sandbox) still shares the UID, mount, PID and network namespaces. It
    cannot present a bearer token any more, but it can rewrite ``settings.json``, the session state and
    the Python stage-gate file. Only a filesystem + network + PID sandbox around every agent process
    closes that, and that is not verified for AI runners (see reports/ordewell-gate-verification.md).

    ``adversarial_env`` / ``adversarial_settings`` exist only so negative tests can prove the driver
    fails closed against an unsafely configured daemon.
    """

    def __init__(
        self,
        *,
        web_server_main: Path,
        core_index_js: Path,
        root: Path,
        workspace: Path,
        node_bin: Optional[str] = None,
        git_bin: Optional[str] = None,
        worktree_isolation: bool = False,
        startup_timeout_seconds: float = 20.0,
        adversarial_env: Optional[Dict[str, str]] = None,
        adversarial_settings: Optional[Dict[str, Any]] = None,
        enforce_safe_settings: bool = True,
        keep_token_file: bool = False,
        review_hold_config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.web_server_main = Path(web_server_main)
        # Opt-in only (POC): public review-hold config for a daemon started from the patched artifact
        # (drivers/review_hold). It carries the operator's PUBLIC key, never a secret.
        self.review_hold_config = dict(review_hold_config) if review_hold_config else None
        self.core_index_js = Path(core_index_js)
        self.root = Path(root).resolve()
        self.workspace = Path(workspace).resolve()
        self.node_exe = node_bin or shutil.which("node")
        self.git_exe = git_bin or shutil.which("git")
        self.worktree_isolation = worktree_isolation
        self.startup_timeout_seconds = _validate_timeout_seconds(startup_timeout_seconds)
        self.adversarial_env = dict(adversarial_env or {})
        self.adversarial_settings = dict(adversarial_settings or {})
        self.enforce_safe_settings = enforce_safe_settings
        self.home_dir = self.root / "daemon-home"
        self.bin_dir = self.root / "daemon-bin"
        self.settings_path = self.home_dir / ".ordewell" / "settings.json"
        self.proc: Optional["subprocess.Popen[str]"] = None
        self.port: Optional[int] = None
        self.token_file: Optional[Path] = None
        self.bearer_token: Optional[str] = None
        # Negative-test knob only: leaves the token file on disk to reproduce the known bypass.
        self.keep_token_file = keep_token_file
        self.agent_cli_log = self.root / "agent-cli-stub.log"
        self.base_url: Optional[str] = None
        self.env: Dict[str, str] = {}

    def _build_env(self) -> Dict[str, str]:
        if not self.node_exe or not self.git_exe:
            raise RuntimeError("node and git executables are required to launch the isolated Ordewell daemon")
        self.home_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.home_dir, 0o700)
        (self.home_dir / ".ordewell").mkdir(exist_ok=True, mode=0o700)
        self.bin_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        node_link = self.bin_dir / "node"
        if not node_link.exists():
            os.symlink(str(Path(self.node_exe).resolve()), node_link)
        # Fail-closed agent CLI stubs: first on PATH, so they shadow anything the daemon's augmented
        # PATH (login shell, well-known bin dirs) would otherwise find. They never exec a real CLI.
        stub = (
            "#!/bin/sh\n"
            f"printf '%s %s\\n' \"$(basename \"$0\")\" \"$*\" >> {shlex.quote(str(self.agent_cli_log))} 2>/dev/null\n"
            "echo 'BLOCKED: agent CLI is disabled in the model-free benchmark daemon' >&2\n"
            "exit 127\n"
        )
        for name in AGENT_CLI_NAMES:
            stub_path = self.bin_dir / name
            if not stub_path.exists():
                stub_path.write_text(stub, encoding="utf-8")
                stub_path.chmod(0o700)
        git_dir = str(Path(self.git_exe).resolve().parent)
        path_parts = [str(self.bin_dir)]
        if git_dir not in ("/usr/bin", "/bin"):
            path_parts.append(git_dir)
        path_parts.extend(["/usr/bin", "/bin"])
        env = {
            "PATH": ":".join(path_parts),
            "HOME": str(self.home_dir),
            "ORDEWELL_SETTINGS_PATH": str(self.settings_path),
            "ORDEWELL_NO_VERSION_CHECK": "1",
            "DO_NOT_TRACK": "1",
            "ORDEWELL_WORKTREE_ISOLATION": "true" if self.worktree_isolation else "false",
            **ordewell_env_contract(),
        }
        if self.review_hold_config is not None:
            env["ORDEWELL_REVIEW_HOLD_CONFIG"] = base64.b64encode(
                json.dumps(self.review_hold_config, sort_keys=True).encode("utf-8")
            ).decode("ascii")
        env.update(self.adversarial_env)
        return env

    def reserve_port(self) -> int:
        """Pick the loopback port before start() so a plan can be seeded exactly once, up front."""
        if self.port is None:
            self.port = _find_free_loopback_port()
        return self.port

    def reachable_agent_clis(self) -> List[str]:
        """Agent CLI names that would NOT resolve to this launcher's fail-closed stub (must be empty)."""
        path = self.env.get("PATH") or self._build_env()["PATH"]
        leaked = []
        for name in AGENT_CLI_NAMES:
            found = shutil.which(name, path=path)
            if found is None or Path(found).resolve() != (self.bin_dir / name).resolve():
                leaked.append(name)
        return leaked

    def agent_cli_invocations(self) -> List[str]:
        """Stub invocations recorded so far (proof the daemon's runner lookups landed on the stubs)."""
        try:
            return self.agent_cli_log.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []

    def seed_session(self, tasks: List[Dict[str, Any]], *, session_id: str, goal: str = "V2 model-free script plan") -> None:
        """Persist a ready, pre-approved plan through @ordewell/core saveSession (no planner, no model)."""
        if not self.env:
            self.env = self._build_env()
        save_script = (
            "const core = require(process.argv[1]);\n"
            "const tasks = JSON.parse(process.argv[2]);\n"
            "const plan = { tasks, runners: ['codex'], status: 'ready', generatedAt: new Date().toISOString() };\n"
            "core.saveSession(plan, process.argv[3], process.argv[4], process.argv[5]);\n"
        )
        subprocess.run(
            [str(self.bin_dir / "node"), "-e", save_script, str(self.core_index_js), json.dumps(tasks), goal,
             str(self.workspace), session_id],
            env=self.env,
            cwd=self.workspace,
            check=True,
            capture_output=True,
            text=True,
            timeout=20.0,
        )

    def start(self) -> "IsolatedOrdewellDaemon":
        if not self.env:
            self.env = self._build_env()
        seeded = {**SAFE_RUN_SETTINGS, "autonomousMode": False, **self.adversarial_settings}
        fd = os.open(self.settings_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(seeded, indent=2) + "\n")
        self.reserve_port()
        self.proc = subprocess.Popen(
            [str(self.bin_dir / "node"), str(self.web_server_main), "--port", str(self.port)],
            env=self.env,
            cwd=self.workspace,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        token_path = self.home_dir / ".ordewell" / f"server-{self.port}.token"
        deadline = time.monotonic() + self.startup_timeout_seconds
        try:
            while True:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"Daemon exited prematurely rc={self.proc.returncode}")
                if token_path.is_file() and token_path.read_text(encoding="utf-8").strip():
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for Ordewell daemon token file")
                time.sleep(0.05)
            refusal = validate_private_token_file(token_path)
            if refusal:
                raise PermissionError(f"BLOCKED_UNSAFE_DAEMON_TOKEN: {refusal}")
            self.bearer_token = token_path.read_text(encoding="utf-8").strip()
            if not self.bearer_token:
                raise PermissionError("BLOCKED_UNSAFE_DAEMON_TOKEN: empty daemon token")
            if self.keep_token_file:
                self.token_file = token_path
            else:
                # Memory-only from here on: the daemon authenticates from its own in-memory copy.
                os.unlink(token_path)
                self.token_file = None
            self.base_url = f"http://127.0.0.1:{self.port}"
            client = self.client()
            while True:
                try:
                    client.get_server()
                    break
                except (OSError, http.client.HTTPException):
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            if self.enforce_safe_settings:
                client.enforce_safe_run_settings()
        except BaseException:
            self.stop()
            raise
        return self

    def client(self, *, timeout_seconds: float = 10.0) -> OrdewellDaemonClient:
        if self.base_url is None or self.bearer_token is None:
            raise RuntimeError("Isolated Ordewell daemon is not running")
        return OrdewellDaemonClient(self.base_url, timeout_seconds=timeout_seconds, bearer_token=self.bearer_token)

    def token_file_present(self) -> bool:
        """True if any daemon token file exists in the private HOME (must be False after start)."""
        return any((self.home_dir / ".ordewell").glob("server-*.token"))

    def kill(self) -> None:
        """SIGKILL the daemon process group (used by post-spawn disconnect tests)."""
        if self.proc is None:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
        except OSError:
            self.proc.kill()
        try:
            self.proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass

    def stop(self) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except OSError:
                self.proc.terminate()
            try:
                self.proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self.kill()
        self.proc = None
        self.bearer_token = None

    def __enter__(self) -> "IsolatedOrdewellDaemon":
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def script_plan_tasks(scripts: Sequence[str], *, read_only: Sequence[bool] = ()) -> List[Dict[str, Any]]:
    """Build a linear, model-free ``type: script`` plan (task-1 -> task-2 -> ...)."""
    tasks: List[Dict[str, Any]] = []
    for idx, script in enumerate(scripts):
        task: Dict[str, Any] = {
            "id": f"task-{idx + 1}",
            "order": idx + 1,
            "title": f"Stage {idx + 1}",
            "description": f"model-free script stage {idx + 1}",
            "type": "script",
            "script": script,
            "status": "pending",
            "dependencies": [f"task-{idx}"] if idx > 0 else [],
        }
        if idx < len(read_only) and read_only[idx]:
            task["readOnly"] = True
        tasks.append(task)
    return tasks


REAL_DAEMON_VERIFIED_SCOPE = (
    "HTTP admission (bearer 401, Origin 403), GET /api/server version",
    "effective settings read-back: Guarded, supervisor off, autorun off, merge-at-gates off",
    "session get/load and execute-command payload contract (task vs taskRef)",
    "single-task run_task on model-free type:script tasks, polled to a terminal state",
    "Task 2 stays pending with zero spawns until explicit ACCEPT + authorization, then starts exactly once",
    "POST /api/plans/{id}/stop",
)
REAL_DAEMON_NOT_VERIFIED_SCOPE = {
    "ai_tasks_structured_runner": "NOT_VERIFIED: type:ai tasks, StructuredRunner, codex app-server and MCP task_complete need a model call",
    "ai_change_task_worktree_merge_gate": "NOT_VERIFIED: an AI change task landing on the integration branch through Ordewell's merge gate",
    "supervisor_act_wakeups": "NOT_VERIFIED: supervisor act/watch wake-up turns are planner model calls; only the off setting is enforced and read back",
    "daemon_side_enforcement": (
        "BLOCKED: pristine 0.13.1 has no per-task review hook; any holder of the bearer token can bypass the Python gate. "
        "The opt-in review_hold POC patch (drivers/review_hold, Ed25519 operator ACCEPT at TaskOrchestrator.claim) refuses "
        "every model-free bypass on a real daemon, but operator-key custody on a same-UID host, the MCP transport and AI "
        "runners are not proven (BLOCKED_EVIDENCE)"
    ),
    "agent_os_isolation": (
        "BLOCKED_EVIDENCE: the daemon token is memory-only and agent CLIs are stubbed in the model-free daemon, "
        "but an unsandboxed daemon child still shares UID/mount/PID/net namespaces and can rewrite settings.json, "
        "session state and the stage-gate file; sandboxing every AI runner (MCP back-channel, egress, git landing) "
        "cannot be proven without a model call"
    ),
}


def probe_real_daemon_contract(
    *,
    web_server_main: Optional[Path] = None,
    core_index_js: Optional[Path] = None,
    node_bin: Optional[str] = None,
    git_bin: Optional[str] = None,
    timeout_seconds: float = 30.0,
) -> Dict[str, Any]:
    """Model-free script/HTTP smoke of the bounded driver path against a real @ordewell/web@0.13.1 daemon.

    The artifacts must be passed explicitly and match the pinned SHA256 values; nothing is discovered
    from /tmp or the environment. A pass is ``REAL_DAEMON_SCRIPT_SMOKE_VERIFIED`` — a script/HTTP scope
    only — and never upgrades the gate status, which stays ``BLOCKED_UNSAFE_AUTOPROGRESSION`` while the
    daemon itself cannot enforce the review hold.
    """

    def not_verified(reason: str, **extra: Any) -> Dict[str, Any]:
        return {
            "schema_version": 2,
            "system": "ordewell",
            "status": "REAL_DAEMON_NOT_VERIFIED",
            "gate_status": "BLOCKED_UNSAFE_AUTOPROGRESSION",
            "exit_code": 1,
            "model_calls": 0,
            "reason": reason,
            **extra,
        }

    node_exe = node_bin or shutil.which("node")
    artifacts = verify_pinned_ordewell_artifacts(web_server_main, core_index_js)
    if not node_exe or not artifacts["ok"]:
        return not_verified(
            "Explicit, hash-pinned @ordewell/web@0.13.1 + @ordewell/core@0.13.1 artifacts (and node) are required; "
            "refusing to auto-discover binaries or substitute mock results: "
            + "; ".join(artifacts["problems"] or ["node executable not found"]),
            artifacts=artifacts,
        )
    assert web_server_main is not None and core_index_js is not None

    resolved_git = git_bin or shutil.which("git")
    if not resolved_git:
        return not_verified("git executable required for synthetic daemon smoke workspace", artifacts=artifacts)
    gv = subprocess.run([resolved_git, "--version"], capture_output=True, text=True, timeout=5)
    parsed = parse_git_version(gv.stdout)
    git_found = f"{parsed[0]}.{parsed[1]}.{parsed[2]}" if parsed else "unknown"
    git_ok = parsed is not None and (parsed[0], parsed[1]) >= MINIMUM_GIT_VERSION

    checks: List[Dict[str, Any]] = []

    def add(cid: str, ok: bool, detail: str) -> None:
        checks.append({"id": cid, "status": "PASS" if ok else "BLOCKED", "detail": detail[:200]})

    with tempfile.TemporaryDirectory(prefix="ordewell-real-daemon-smoke-") as tmp:
        root = Path(tmp).resolve()
        ws = root / "workspace"
        ws.mkdir(parents=True)
        git_env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        for args in (
            ["init", "-b", "master"],
            ["config", "user.email", "smoke@local"],
            ["config", "user.name", "Smoke"],
        ):
            subprocess.run([resolved_git, *args], cwd=ws, check=True, capture_output=True, env=git_env)
        (ws / "README.md").write_text("smoke\n", encoding="utf-8")
        (ws / ".gitignore").write_text(DAEMON_STATE_DIR + "/\n", encoding="utf-8")
        subprocess.run([resolved_git, "add", "README.md", ".gitignore"], cwd=ws, check=True, capture_output=True, env=git_env)
        subprocess.run([resolved_git, "commit", "-m", "init"], cwd=ws, check=True, capture_output=True, env=git_env)
        head = subprocess.run(
            [resolved_git, "rev-parse", "HEAD"], cwd=ws, check=True, capture_output=True, text=True, env=git_env
        ).stdout.strip()

        marker1 = root / "task1.ran"
        marker2 = root / "task2.ran"
        marker3 = root / "task3.ran"
        session_id = "sess-real-smoke-01"
        delay_seconds = 2
        daemon = IsolatedOrdewellDaemon(
            web_server_main=web_server_main,
            core_index_js=core_index_js,
            root=root,
            workspace=ws,
            node_bin=node_exe,
            git_bin=resolved_git,
            worktree_isolation=False,
            startup_timeout_seconds=min(30.0, timeout_seconds),
        )
        try:
            daemon.seed_session(
                script_plan_tasks(
                    [
                        f"sleep {delay_seconds} && echo ran >> {json.dumps(str(marker1))}",
                        f"echo ran >> {json.dumps(str(marker2))}",
                        f"echo ran >> {json.dumps(str(marker3))}",
                    ]
                ),
                session_id=session_id,
            )
            reachable = daemon.reachable_agent_clis()
            add(
                "agent_cli_fail_closed_stubs",
                not reachable,
                f"agent CLI names not shadowed by fail-closed stubs: {reachable or 'none'}",
            )
            daemon.start()
            assert daemon.base_url is not None and daemon.bearer_token is not None
            add(
                "daemon_token_memory_only",
                not daemon.token_file_present(),
                f"token file present after start: {daemon.token_file_present()}",
            )

            unauth_client = OrdewellDaemonClient(daemon.base_url, timeout_seconds=5.0)
            try:
                unauth_client.get_server()
                add("bearer_401", False, "Expected HTTP 401 without token")
            except RuntimeError as exc:
                add("bearer_401", "HTTP 401" in str(exc), str(exc))

            auth_client = daemon.client(timeout_seconds=10.0)
            try:
                auth_client._request("GET", "/api/server", extra_headers={"Origin": "http://evil.example"})
                add("origin_403", False, "Expected HTTP 403 on Origin")
            except RuntimeError as exc:
                add("origin_403", "HTTP 403" in str(exc), str(exc))

            srv = auth_client.get_server()
            add("server_info", srv.get("version") == PINNED_ORDEWELL_VERSION, f"version={srv.get('version')}")

            sess = auth_client.get_session(session_id, workspace=str(ws))
            loaded = auth_client.load_session(session_id, workspace=str(ws))
            add("session_get_and_load", bool(loaded.get("ok")) and isinstance(sess.get("plan"), dict), f"loaded={loaded.get('ok')}")

            unsafe = evaluate_effective_settings(auth_client.get_settings(session_id=session_id, workspace=str(ws)))
            add("effective_settings_conservative", not unsafe, f"violations={unsafe or 'none'}")

            # Legacy wrong key 'taskRef' must be refused 400 by the real daemon.
            try:
                sid = urllib.parse.quote(session_id, safe="")
                auth_client._request("POST", f"/api/plans/{sid}/execute-command", {"command": "run_task", "taskRef": "task-1"})
                add("task_field_contract", False, "Unexpectedly accepted taskRef")
            except RuntimeError as exc:
                add("task_field_contract", "HTTP 400" in str(exc), str(exc))

            guard = StageGateGuard(root / "gate" / "stage_gate.json")
            guard.authorize_stage(
                stage="task1", operator_token=os.urandom(16).hex(), base_commit=head, workspace=ws, session_id=session_id
            )
            boundary = OrdewellOrchestrationBoundary(
                workspace=ws,
                guard=guard,
                daemon_url=daemon.base_url,
                session_id=session_id,
                bearer_token=daemon.bearer_token,
                skip_generate_when_loaded=True,
                allow_no_isolation_diff=True,
                git_bin=resolved_git,
                timeout_seconds=timeout_seconds,
                execution_mode="real_daemon_script_smoke",
            )

            # While task-1 is still running, a direct run_task on dependent task-2 must be refused by the daemon.
            race: Dict[str, Any] = {}

            def _race_task2() -> None:
                try:
                    daemon.client(timeout_seconds=5.0).execute_command(
                        session_id, command="run_task", workspace=str(ws), task_ref="task-2"
                    )
                    race["result"] = "accepted"
                except RuntimeError as exc:
                    race["result"] = str(exc)
                except Exception as exc:  # noqa: BLE001 - recorded, never masked
                    race["result"] = f"{type(exc).__name__}: {exc}"

            racer = threading.Timer(delay_seconds / 2.0, _race_task2)
            racer.start()
            t0 = time.monotonic()
            r1 = boundary.execute_bounded_stage("task1", goal="Stage 1")
            waited = time.monotonic() - t0
            racer.join(timeout=10.0)
            add(
                "long_running_task_polled_to_terminal",
                r1.get("overall_status") == "PASS_PENDING_REVIEW" and waited >= delay_seconds and marker1.is_file(),
                f"status={r1.get('overall_status')} waited={waited:.2f}s marker={marker1.is_file()} reason={r1.get('reason', '')}",
            )
            add("race_task_2_refused", "HTTP 400" in str(race.get("result")), str(race.get("result")))

            time.sleep(1.0)
            post = auth_client.get_session(session_id, workspace=str(ws))
            activity = (post.get("run") or {}).get("activity") or {}
            status_map = {t.get("id"): t.get("status") for t in ((post.get("run") or {}).get("tasks") or []) if isinstance(t, dict)}
            add(
                "no_task2_autostart",
                not marker2.exists()
                and not any(activity.get(k) for k in ("starting", "running", "scheduled", "advancesOnItsOwn"))
                and status_map.get("task-1") == "completed"
                and status_map.get("task-2") == "pending",
                f"statuses={status_map} activity={activity}",
            )

            r2_early = boundary.execute_bounded_stage("task2", goal="Stage 2")
            add(
                "task2_blocked_without_accept",
                r2_early.get("overall_status") == "BLOCKED"
                and r2_early.get("command_dispatched") is False
                and not marker2.exists(),
                f"status={r2_early.get('overall_status')} reason={r2_early.get('reason', '')}",
            )

            guard.accept_review(stage="task1", operator_token=os.urandom(16).hex(), accepted_commit=head)
            guard.authorize_stage(stage="task2", operator_token=os.urandom(16).hex(), base_commit=head)
            r2 = boundary.execute_bounded_stage("task2", goal="Stage 2")
            time.sleep(0.5)
            lines2 = marker2.read_text(encoding="utf-8").splitlines() if marker2.is_file() else []
            add(
                "accept_then_single_task2_start",
                r2.get("overall_status") == "PASS_PENDING_REVIEW" and len(lines2) == 1 and not marker3.exists(),
                f"status={r2.get('overall_status')} task2_runs={len(lines2)} task3_ran={marker3.exists()} reason={r2.get('reason', '')}",
            )

            stop_res = auth_client.stop_execution(session_id)
            add("stop_endpoint", stop_res.get("status") == "stopped", str(stop_res))
            real_cli_state = [n for n in (".codex", ".claude", ".gemini") if (daemon.home_dir / n).exists()]
            add(
                "no_real_agent_cli_executed",
                not real_cli_state,
                f"agent CLI state dirs in daemon HOME: {real_cli_state or 'none'}; stub invocations={len(daemon.agent_cli_invocations())}",
            )

        except Exception as exc:  # noqa: BLE001 - any failure is a NOT_VERIFIED result, never a pass
            return not_verified(
                f"Real daemon smoke error: {type(exc).__name__}: {exc}",
                git_version=git_found,
                git_min_2_38="PASS" if git_ok else "BLOCKED",
                artifacts=artifacts,
                checks=checks,
            )
        finally:
            daemon.stop()

    all_pass = bool(checks) and all(c["status"] == "PASS" for c in checks)
    return {
        "schema_version": 2,
        "system": "ordewell",
        "daemon_version": PINNED_ORDEWELL_VERSION,
        "status": "REAL_DAEMON_SCRIPT_SMOKE_VERIFIED" if all_pass else "REAL_DAEMON_NOT_VERIFIED",
        # Deliberately not upgraded by a script/HTTP smoke: see REAL_DAEMON_NOT_VERIFIED_SCOPE.
        "gate_status": "BLOCKED_UNSAFE_AUTOPROGRESSION",
        "exit_code": 0 if all_pass else 1,
        "model_calls": 0,
        "git_version": git_found,
        "git_min_2_38": "PASS" if git_ok else "BLOCKED",
        "artifacts": artifacts,
        "verified_scope": list(REAL_DAEMON_VERIFIED_SCOPE) if all_pass else [],
        "not_verified_scope": dict(REAL_DAEMON_NOT_VERIFIED_SCOPE),
        "checks": checks,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Canonical Ordewell v0.13.1 V2 Benchmark Driver")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight", action="store_true", help="Fail-closed Ordewell v0.13.1 prerequisite check")
    mode.add_argument("--dry-run", action="store_true", help="Model-free sandbox + external StageGateGuard dry-run")
    mode.add_argument("--daemon-smoke", action="store_true", help="Model-free HTTP contract probe on real @ordewell/web")
    mode.add_argument("--run", action="store_true", help="Double-locked live run entrypoint (requires --confirm-live)")
    parser.add_argument("--confirm-live", action="store_true", help="Explicit confirmation required together with --run")
    parser.add_argument("--git-bin", default=None, help="Path to isolated git >= 2.38 binary")
    parser.add_argument("--ordewell-bin", default=None, help="Path to isolated ordewell v0.13.1 binary")
    parser.add_argument("--web-server-main", type=Path, default=None, help="Path to @ordewell/web server/main.js")
    parser.add_argument("--core-index-js", type=Path, default=None, help="Path to @ordewell/core dist/index.js")
    parser.add_argument("--expected-starter-sha256", default=None)
    parser.add_argument("--timeout-seconds", type=float, default=120.0)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.preflight:
        report = run_preflight(
            git_bin=args.git_bin,
            ordewell_bin=args.ordewell_bin,
            expected_starter_sha256=args.expected_starter_sha256,
            timeout_seconds=args.timeout_seconds,
        )
    elif args.dry_run:
        report = execute_dry_run()
    elif args.daemon_smoke:
        report = probe_real_daemon_contract(
            web_server_main=args.web_server_main,
            core_index_js=args.core_index_js,
            git_bin=args.git_bin,
            timeout_seconds=min(30.0, args.timeout_seconds),
        )
    else:
        report = execute_live_run(
            confirm_live=args.confirm_live,
            git_bin=args.git_bin,
            ordewell_bin=args.ordewell_bin,
            expected_starter_sha256=args.expected_starter_sha256,
            timeout_seconds=args.timeout_seconds,
        )

    output = json.dumps(redact_payload(report), indent=2)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(output + "\n", encoding="utf-8")
    print(output)
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
