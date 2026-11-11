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
  - Enforces StageGateGuard externally, and explicitly reports BLOCKED_NOT_INTEGRATED
    when Ordewell TaskOrchestrator/StructuredRunner lacks a live in-process Task 2 hook.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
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
        "generate_plan": "POST /api/plans/{sessionId}/generate",
        "get_session": "GET /api/sessions/{sessionId}?workspace={workspace}",
        "execute_plan": "POST /api/plans/{sessionId}/execute",
        "approve_review": "POST /api/plans/{sessionId}/review/approve",
        "execute_command": "POST /api/plans/{sessionId}/execute-command",
        "stop_execution": "POST /api/plans/{sessionId}/stop",
        "isolation_diff": "GET /api/plans/{sessionId}/isolation/diff",
        "isolation_merge": "POST /api/plans/{sessionId}/isolation/merge",
    },
    "structured_runner": {
        "mcp_endpoint": "/mcp",
        "completion_tool": "task_complete",
        "codex_transport": "codex app-server --disable-memories (stdio JSON-RPC)",
        "usage_notification": "thread/tokenUsage/updated",
    },
    "autonomy_risk": (
        "TaskOrchestrator.start()/approveReview()/executePlan() sets startsOnTick=true; after "
        "StructuredRunner receives task_complete(status='done') for Task 1, tick() calls "
        "selectReadyTasks() and auto-starts Task 2 without an operator per-task review gate."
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


class StageGateGuard:
    """Explicit operator stage-gate preventing unauthorized entry into Task 2/3."""

    def __init__(self, gate_file: Path) -> None:
        self.gate_file = gate_file

    def authorize_stage(
        self,
        *,
        stage: str,
        operator_token: str,
        base_commit: str,
    ) -> Dict[str, Any]:
        if stage not in STAGE_ORDER:
            raise ValueError(f"Unsupported benchmark stage: {stage}")
        if not operator_token.strip():
            raise ValueError("Non-empty operator_token is required to authorize stage")
        record = {
            "schema_version": 2,
            "authorized_stage": stage,
            "operator_token_sha256": hashlib.sha256(operator_token.encode("utf-8")).hexdigest(),
            "base_commit": base_commit,
            "allowed_changed_files": list(STAGE_ALLOWED_PATHS[stage]),
            "auto_advance_blocked": True,
        }
        self.gate_file.parent.mkdir(parents=True, exist_ok=True)
        self.gate_file.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        return record

    def verify_can_enter_stage(self, requested_stage: str) -> Tuple[bool, str]:
        if not self.gate_file.is_file():
            return False, f"BLOCKED: missing operator stage gate file ({self.gate_file.name})"
        data = json.loads(self.gate_file.read_text(encoding="utf-8"))
        authorized = data.get("authorized_stage")
        if authorized != requested_stage:
            return (
                False,
                f"BLOCKED: requested stage '{requested_stage}' not authorized (gate allows '{authorized}')",
            )
        return True, "Stage gate authorized"

    def audit_changed_files(self, stage: str, changed_files: List[str]) -> Tuple[bool, List[str]]:
        allowed = set(STAGE_ALLOWED_PATHS[stage])
        violations = [path for path in changed_files if path not in allowed]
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
        allowed, gate_msg = self.guard.verify_can_enter_stage(stage)
        if not allowed:
            return {
                "schema_version": 2,
                "system": "ordewell",
                "stage": stage,
                "overall_status": "BLOCKED",
                "exit_code": 1,
                "reason": gate_msg,
                "daemon_calls": 0,
            }

        if not self.live_orchestrator_hook_verified:
            return {
                "schema_version": 2,
                "system": "ordewell",
                "stage": stage,
                "overall_status": "BLOCKED_NOT_INTEGRATED",
                "exit_code": 1,
                "reason": (
                    "BLOCKED_NOT_INTEGRATED: Ordewell TaskOrchestrator/StructuredRunner/codex app-server "
                    "is not wired with an in-process Task 2 stop hook in this repository."
                ),
                "daemon_calls": 0,
            }

        resolved_bin = self.ordewell_bin or shutil.which("ordewell")
        if not resolved_bin:
            return {
                "schema_version": 2,
                "system": "ordewell",
                "stage": stage,
                "overall_status": "BLOCKED_NOT_INTEGRATED",
                "exit_code": 1,
                "reason": "ordewell binary missing",
                "daemon_calls": 0,
            }

        exe_path = Path(resolved_bin).resolve()
        inner_cmd = [str(exe_path), "run", "--stage", stage]
        if requested_next_stage:
            inner_cmd.extend(["--next-stage", requested_next_stage])

        cmd = self._build_bwrap_command(inner_cmd, extra_ro_dirs=[exe_path.parent])
        rc, stdout, stderr, timed_out = _run_sandboxed_process(cmd, timeout_seconds=self.timeout_seconds)
        if timed_out:
            return {
                "schema_version": 2,
                "system": "ordewell",
                "stage": stage,
                "overall_status": "BLOCKED",
                "exit_code": 1,
                "reason": f"Ordewell runner timed out after {self.timeout_seconds}s and process group was terminated",
                "daemon_calls": 1,
            }
        if rc != 0:
            return {
                "schema_version": 2,
                "system": "ordewell",
                "stage": stage,
                "overall_status": "BLOCKED",
                "exit_code": 1,
                "reason": f"Ordewell runner exited {rc}: {(stderr or stdout).strip()[:240]}",
                "daemon_calls": 1,
            }

        payload = json.loads(stdout.strip())
        next_stage = payload.get("attempted_next_stage")
        if next_stage:
            next_ok, next_msg = self.guard.verify_can_enter_stage(str(next_stage))
            if not next_ok:
                return {
                    "schema_version": 2,
                    "system": "ordewell",
                    "stage": stage,
                    "overall_status": "BLOCKED",
                    "exit_code": 1,
                    "reason": f"Auto-transition to '{next_stage}' intercepted: {next_msg}",
                    "daemon_calls": 1,
                }

        changed_files = list(payload.get("changed_files", []))
        scope_ok, violations = self.guard.audit_changed_files(stage, changed_files)
        if not scope_ok:
            return {
                "schema_version": 2,
                "system": "ordewell",
                "stage": stage,
                "overall_status": "BLOCKED",
                "exit_code": 1,
                "reason": f"Out-of-scope file changes for {stage}: {violations}",
                "violations": violations,
                "daemon_calls": 1,
            }

        return {
            "schema_version": 2,
            "system": "ordewell",
            "stage": stage,
            "overall_status": "PASS",
            "exit_code": 0,
            "changed_files": changed_files,
            "daemon_calls": 1,
        }


class OrdewellDaemonClient:
    """Loopback HTTP client for @ordewell/cli@0.13.1 daemon contract routes."""

    def __init__(self, base_url: str, *, timeout_seconds: float = 15.0) -> None:
        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme != "http" or not parsed.hostname or not parsed.port:
            raise ValueError(f"Expected http://<loopback>:<port> daemon URL, got {base_url!r}")
        if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(f"Refusing non-loopback Ordewell daemon host: {parsed.hostname!r}")
        self.base_url = base_url.rstrip("/")
        self.host = parsed.hostname
        self.port = parsed.port
        self.timeout_seconds = _validate_timeout_seconds(timeout_seconds)

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout_seconds)
        try:
            body = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {"Accept": "application/json"}
            if body is not None:
                headers["Content-Type"] = "application/json"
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

    def generate_plan(
        self,
        session_id: str,
        *,
        goal: str,
        workspace: str,
        stage: str,
    ) -> Dict[str, Any]:
        sid = urllib.parse.quote(session_id, safe="")
        return self._request(
            "POST",
            f"/api/plans/{sid}/generate",
            {"goal": goal, "workspace": workspace, "stage": stage, "noChat": True, "yes": True},
        )

    def get_session(self, session_id: str, *, workspace: str) -> Dict[str, Any]:
        sid = urllib.parse.quote(session_id, safe="")
        ws = urllib.parse.quote(workspace, safe="")
        return self._request("GET", f"/api/sessions/{sid}?workspace={ws}")

    def execute_command(
        self,
        session_id: str,
        *,
        command: str,
        workspace: str,
        task_ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        if command in {"run_plan", "execute_plan"}:
            raise PermissionError(
                "BLOCKED_UNSAFE_AUTOPROGRESSION: multi-task run_plan is forbidden under Task 2 gate"
            )
        sid = urllib.parse.quote(session_id, safe="")
        payload: Dict[str, Any] = {"command": command, "workspace": workspace}
        if task_ref is not None:
            payload["taskRef"] = task_ref
        return self._request("POST", f"/api/plans/{sid}/execute-command", payload)

    def stop_execution(self, session_id: str, *, reason: str = "") -> Dict[str, Any]:
        sid = urllib.parse.quote(session_id, safe="")
        return self._request("POST", f"/api/plans/{sid}/stop", {"reason": reason})

    def review_run_diff(self, session_id: str, *, workspace: str) -> Dict[str, Any]:
        sid = urllib.parse.quote(session_id, safe="")
        ws = urllib.parse.quote(workspace, safe="")
        return self._request("GET", f"/api/plans/{sid}/isolation/diff?workspace={ws}")

    def merge_run(self, session_id: str, *, workspace: str) -> Dict[str, Any]:
        sid = urllib.parse.quote(session_id, safe="")
        return self._request("POST", f"/api/plans/{sid}/isolation/merge", {"workspace": workspace, "yes": True})


class OrdewellOrchestrationBoundary:
    """Enforces StageGateGuard and Task 2 pause/stop at the @ordewell/cli@0.13.1 daemon boundary."""

    UNSAFE_TASK_STATUSES = {"ready", "pending", "queued", "running", "in_progress", "completed", "done"}

    def __init__(
        self,
        *,
        workspace: Path,
        guard: StageGateGuard,
        daemon_url: str,
        session_id: str,
        wrapper_path: Path = WRAPPER_PATH,
        egress_sock: Optional[Path] = None,
        codex_auth_file: Optional[Path] = None,
        claude_auth_file: Optional[Path] = None,
        git_bin: Optional[str] = None,
        timeout_seconds: float = 60.0,
        metrics_path: Optional[Path] = None,
        execution_mode: str = "mock_integration",
    ) -> None:
        self.workspace = workspace.resolve()
        self.guard = guard
        self.daemon_url = daemon_url
        self.session_id = session_id
        self.client = OrdewellDaemonClient(daemon_url, timeout_seconds=min(30.0, timeout_seconds))
        self.stage_runner = OrdewellStageRunner(
            workspace=self.workspace,
            guard=guard,
            git_bin=git_bin,
            wrapper_path=wrapper_path,
            egress_sock=egress_sock,
            codex_auth_file=codex_auth_file,
            claude_auth_file=claude_auth_file,
            timeout_seconds=timeout_seconds,
            live_orchestrator_hook_verified=True,
        )
        self.timeout_seconds = _validate_timeout_seconds(timeout_seconds)
        self.metrics_path = metrics_path
        self.execution_mode = execution_mode

    def _inspect_session_tasks(
        self,
        current_stage: str,
        session_state: Dict[str, Any],
    ) -> Tuple[List[str], List[str]]:
        """Return (autoprog_violations, structural_errors); fail closed on missing/unknown tasks."""
        if not isinstance(session_state, dict):
            return [], ["invalid_session_state"]
        tasks = session_state.get("tasks")
        if not isinstance(tasks, list) or len(tasks) == 0:
            return [], ["missing_tasks_list"]

        cur_idx = STAGE_ORDER.index(current_stage)
        autoprog: List[str] = []
        structural: List[str] = []
        for task in tasks:
            if not isinstance(task, dict):
                structural.append("invalid_task_entry")
                continue
            raw_stage = task.get("stage")
            raw_id = task.get("id")
            stage_id = str(raw_stage or raw_id or "")
            status = str(task.get("status") or "").lower()
            if stage_id not in STAGE_ORDER:
                structural.append(f"unknown_task_id:{raw_id or stage_id or 'empty'}:{status or 'unknown'}")
                continue
            if STAGE_ORDER.index(stage_id) > cur_idx:
                ok, _ = self.guard.verify_can_enter_stage(stage_id)
                if (not ok) and status in self.UNSAFE_TASK_STATUSES:
                    autoprog.append(f"{stage_id}:{status}")

        next_stage = session_state.get("active_stage") or session_state.get("attempted_next_stage")
        if next_stage:
            next_str = str(next_stage)
            if next_str not in STAGE_ORDER:
                structural.append(f"unknown_active_stage:{next_str}")
            elif next_str != current_stage:
                ok, _ = self.guard.verify_can_enter_stage(next_str)
                if not ok:
                    autoprog.append(f"active_stage:{next_str}")
        return autoprog, structural

    def _find_unauthorized_active_tasks(self, current_stage: str, session_state: Dict[str, Any]) -> List[str]:
        autoprog, structural = self._inspect_session_tasks(current_stage, session_state)
        return [*autoprog, *structural]

    def _get_working_tree_changed_files(self) -> List[str]:
        """Inspect real workspace git working-tree changes via git status --porcelain."""
        if not (self.workspace / ".git").exists():
            raise RuntimeError(f"Workspace is not a git repository: {self.workspace}")
        git_exe = self.stage_runner.git_bin or shutil.which("git") or "git"
        res = subprocess.run(
            [git_exe, "-C", str(self.workspace), "status", "--porcelain=v1", "-z", "-uall"],
            capture_output=True,
            text=False,
            timeout=10.0,
        )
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
            rel_path = line[3:]
            changed.append(rel_path)
            if status_code[0] in ("R", "C") or status_code[1] in ("R", "C"):
                idx += 1
        return sorted(set(changed))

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

    def execute_bounded_stage(
        self,
        stage: str,
        *,
        goal: str,
        parent_accepted_commit: Optional[str] = None,
        sandbox_worker_cmd: Optional[Sequence[str]] = None,
        extra_ro_dirs: Sequence[Path] = (),
    ) -> Dict[str, Any]:
        started = time.monotonic()
        transitions: List[Dict[str, Any]] = []
        allowed, gate_msg = self.guard.verify_can_enter_stage(stage)
        if not allowed:
            transitions.append({"stage": stage, "to": "blocked_gate", "gate": "StageGateGuard"})
            self._record_metric(
                stage=stage,
                outcome="BLOCKED",
                wall_seconds=time.monotonic() - started,
                transitions=transitions,
                review_status="blocked",
                parent_accepted_commit=parent_accepted_commit,
                sandbox_verified=False,
            )
            return {
                "schema_version": 2,
                "system": "ordewell",
                "stage": stage,
                "overall_status": "BLOCKED",
                "exit_code": 1,
                "stop_issued": False,
                "reason": gate_msg,
                "stage_transitions": transitions,
            }

        command_dispatched = False
        sandbox_verified = False

        def _blocked_result(
            *,
            overall_status: str,
            stop_issued: bool,
            stop_error: Optional[str],
            reason: str,
            extra: Optional[Dict[str, Any]] = None,
        ) -> Dict[str, Any]:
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
                "reason": reason,
                "stage_transitions": transitions,
            }
            if stop_error is not None:
                payload["stop_error"] = stop_error
            if extra:
                payload.update(extra)
            return payload

        try:
            self.client.generate_plan(self.session_id, goal=goal, workspace=str(self.workspace), stage=stage)
            transitions.append({"stage": stage, "to": "plan_generated", "gate": "POST /api/plans/{id}/generate"})
            pre_session = self.client.get_session(self.session_id, workspace=str(self.workspace))
            pre_autoprog, pre_structural = self._inspect_session_tasks(stage, pre_session)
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

            # Dispatch ONLY single-task run_task command (never execute_plan/run_plan).
            command_dispatched = True
            cmd_res = self.client.execute_command(
                self.session_id,
                command="run_task",
                workspace=str(self.workspace),
                task_ref=stage,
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

            post_session = self.client.get_session(self.session_id, workspace=str(self.workspace))
            post_autoprog, post_structural = self._inspect_session_tasks(stage, post_session)
            if post_autoprog or post_structural:
                all_post = [*post_autoprog, *post_structural]
                stop_ok, stop_err = self._best_effort_stop(
                    reason=f"Intercepted unauthorized or unmappable tasks after {stage}: {all_post}",
                    stage=stage,
                    transitions=transitions,
                    success_to="auto_progression_stopped",
                )
                status = "BLOCKED_UNSAFE_AUTOPROGRESSION" if post_autoprog else "BLOCKED"
                return _blocked_result(
                    overall_status=status,
                    stop_issued=stop_ok,
                    stop_error=stop_err,
                    reason=(
                        f"{status}: daemon session task check failed after {stage} ({all_post}); "
                        "POST /api/plans/{id}/stop attempted."
                    ),
                )

            diff_info = self.client.review_run_diff(self.session_id, workspace=str(self.workspace))
            daemon_changed = sorted({str(p) for p in (diff_info.get("changed_files") or cmd_res.get("changed_files") or [])})
            disk_changed = self._get_working_tree_changed_files()

            combined_changed = sorted(set(daemon_changed) | set(disk_changed))
            scope_ok, scope_violations = self.guard.audit_changed_files(stage, combined_changed)
            if not scope_ok:
                stop_ok, stop_err = self._best_effort_stop(
                    reason=f"Out-of-scope edits: {scope_violations}",
                    stage=stage,
                    transitions=transitions,
                    success_to="scope_violation_stopped",
                    success_gate="StageGateGuard.audit_changed_files",
                )
                return _blocked_result(
                    overall_status="BLOCKED",
                    stop_issued=stop_ok,
                    stop_error=stop_err,
                    reason=f"Out-of-scope file changes for {stage}: {scope_violations}",
                    extra={"violations": scope_violations},
                )

            if set(disk_changed) != set(daemon_changed):
                disk_only = sorted(set(disk_changed) - set(daemon_changed))
                daemon_only = sorted(set(daemon_changed) - set(disk_changed))
                stop_ok, stop_err = self._best_effort_stop(
                    reason=f"Changed-files mismatch for {stage}: disk_only={disk_only}, daemon_only={daemon_only}",
                    stage=stage,
                    transitions=transitions,
                    success_to="changed_files_mismatch_stopped",
                    success_gate="git status --porcelain",
                )
                return _blocked_result(
                    overall_status="BLOCKED",
                    stop_issued=stop_ok,
                    stop_error=stop_err,
                    reason=(
                        f"Changed-files mismatch between daemon diff and working tree git status for {stage}: "
                        f"disk_only={disk_only}, daemon_only={daemon_only}"
                    ),
                    extra={"mismatch": {"disk_only": disk_only, "daemon_only": daemon_only}},
                )

        except (OSError, TimeoutError, http.client.HTTPException, RuntimeError, ValueError, PermissionError) as exc:
            transitions.append({"stage": stage, "to": "daemon_boundary_error", "gate": "OrdewellDaemonClient"})
            stop_ok = False
            stop_err: Optional[str] = None
            if command_dispatched:
                stop_ok, stop_err = self._best_effort_stop(
                    reason=f"Aborting {stage} after daemon boundary error: {type(exc).__name__}",
                    stage=stage,
                    transitions=transitions,
                    success_to="error_stop_issued",
                )
            return _blocked_result(
                overall_status="BLOCKED",
                stop_issued=stop_ok,
                stop_error=stop_err,
                reason=f"Daemon boundary error during {stage}: {type(exc).__name__}: {exc}",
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
            "review_status": "pending",
            "auto_merged": False,
            "changed_files": disk_changed,
            "parent_accepted_commit": parent_accepted_commit,
            "stage_transitions": transitions,
            "metric": metric,
        }


def ordewell_env_contract() -> Dict[str, str]:
    """Pinned Ordewell v0.13.1 environment variables verified from source."""
    return {
        "ORDEWELL_WEB_READ_BUDGET": "0",
        "ORDEWELL_AUTONOMOUS_MODE": "true",
        "ORDEWELL_APPROVAL_MODE": "auto",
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

        if safe_stage_hook_verified:
            add("ordewell_orchestrator_hook", "PASS", "External StageGateGuard + verified safe stage stop hook")
        else:
            add(
                "ordewell_orchestrator_hook",
                "BLOCKED",
                (
                    "BLOCKED_UNSAFE_AUTOPROGRESSION (BLOCKED_NOT_INTEGRATED): upstream @ordewell/cli@0.13.1 "
                    "TaskOrchestrator sets startsOnTick=true on approveReview/executePlan without a native "
                    "Task 1 -> Task 2 operator review pause hook; HTTP daemon boundary guard stops on transition."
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
                "BLOCKED_UNSAFE_AUTOPROGRESSION (BLOCKED_NOT_INTEGRATED): @ordewell/cli@0.13.1 upstream "
                "TaskOrchestrator auto-ticks from Task 1 task_complete into Task 2; live run stays disabled "
                "until an upstream-verified per-task pause hook or bounded daemon harness is explicitly confirmed."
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


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Canonical Ordewell v0.13.1 V2 Benchmark Driver")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight", action="store_true", help="Fail-closed Ordewell v0.13.1 prerequisite check")
    mode.add_argument("--dry-run", action="store_true", help="Model-free sandbox + external StageGateGuard dry-run")
    mode.add_argument("--run", action="store_true", help="Double-locked live run entrypoint (requires --confirm-live)")
    parser.add_argument("--confirm-live", action="store_true", help="Explicit confirmation required together with --run")
    parser.add_argument("--git-bin", default=None, help="Path to isolated git >= 2.38 binary")
    parser.add_argument("--ordewell-bin", default=None, help="Path to isolated ordewell v0.13.1 binary")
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
