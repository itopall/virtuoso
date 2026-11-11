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
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple


DRIVERS_DIR = Path(__file__).resolve().parent
BENCHMARK_ROOT = DRIVERS_DIR.parent
STARTER_DIR = BENCHMARK_ROOT / "starter" / "stock-reserve-service"
PROMPTS_DIR = BENCHMARK_ROOT / "specifications" / "prompts"
MANIFEST_PATH = BENCHMARK_ROOT / "manifest.json"
WRAPPER_PATH = DRIVERS_DIR / "bwrap_wrapper.sh"
PROXY_PATH = DRIVERS_DIR / "allowlist_proxy.py"

PINNED_ORDEWELL_VERSION = "0.13.1"
PINNED_ORDEWELL_TAG_COMMIT = "960ec1fd9bcbcf1f6c019b9883be6b0c86eb8c40"
MINIMUM_GIT_VERSION = (2, 38)

STAGE_ORDER = ("task1", "task2", "task3")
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


class OrdewellStageRunner:
    """Bounded stage runner enforcing StageGateGuard + bwrap around Ordewell CLI/daemon."""

    def __init__(
        self,
        *,
        workspace: Path,
        guard: StageGateGuard,
        ordewell_bin: Optional[str] = None,
        wrapper_path: Path = WRAPPER_PATH,
        live_orchestrator_hook_verified: bool = False,
    ) -> None:
        self.workspace = workspace.resolve()
        self.guard = guard
        self.ordewell_bin = ordewell_bin
        self.wrapper_path = wrapper_path.resolve()
        self.live_orchestrator_hook_verified = live_orchestrator_hook_verified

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
        ro_dirs: List[str] = []
        if not str(exe_path.parent).startswith(("/usr", "/bin", "/lib")):
            ro_dirs.extend(["--ro-dir", str(exe_path.parent)])

        cmd = [
            str(self.wrapper_path),
            "--workspace",
            str(self.workspace),
            "--workdir",
            "/workspace",
            *ro_dirs,
            "--",
            str(exe_path),
            "run",
            "--stage",
            stage,
        ]
        if requested_next_stage:
            cmd.extend(["--next-stage", requested_next_stage])

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20.0)
        if proc.returncode != 0:
            return {
                "schema_version": 2,
                "system": "ordewell",
                "stage": stage,
                "overall_status": "BLOCKED",
                "exit_code": 1,
                "reason": f"Ordewell runner exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:240]}",
                "daemon_calls": 1,
            }

        payload = json.loads(proc.stdout.strip())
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
) -> Dict[str, Any]:
    """Fail-closed preflight for Ordewell v0.13.1."""
    checks: List[Dict[str, Any]] = []

    def add(cid: str, status: str, detail: str) -> None:
        checks.append({"id": cid, "status": status, "detail": detail})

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
        if auth_file_env and Path(auth_file_env).is_file():
            add("auth_env", "PASS", "ORDEWELL_BENCHMARK_AUTH_FILE verified")
        elif openai_key_env:
            add("auth_env", "PASS", "OPENAI_API_KEY present")
        else:
            add(
                "auth_env",
                "BLOCKED",
                "Missing isolated Ordewell agent auth (set ORDEWELL_BENCHMARK_AUTH_FILE or OPENAI_API_KEY)",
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

        add(
            "ordewell_orchestrator_hook",
            "BLOCKED",
            "BLOCKED_NOT_INTEGRATED: StageGateGuard is external only; Ordewell TaskOrchestrator/StructuredRunner/codex app-server live hook is not wired",
        )

    blocked = any(item["status"] != "PASS" for item in checks)
    return {
        "schema_version": 2,
        "system": "ordewell",
        "pinned_version": PINNED_ORDEWELL_VERSION,
        "pinned_tag_commit": PINNED_ORDEWELL_TAG_COMMIT,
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

        probe = subprocess.run(
            [
                str(WRAPPER_PATH),
                "--workspace",
                str(ws),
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


def execute_live_run_stub() -> Dict[str, Any]:
    """Fail-closed live run entrypoint when Ordewell orchestration hook is not integrated."""
    return {
        "schema_version": 2,
        "system": "ordewell",
        "pinned_version": PINNED_ORDEWELL_VERSION,
        "mode": "live_run",
        "overall_status": "BLOCKED_NOT_INTEGRATED",
        "exit_code": 1,
        "model_calls": 0,
        "daemon_calls": 0,
        "reason": (
            "BLOCKED_NOT_INTEGRATED: @ordewell/cli@0.13.1 TaskOrchestrator/StructuredRunner/"
            "codex app-server is not integrated in this host/repo with an in-process Task 2 hook."
        ),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Canonical Ordewell v0.13.1 V2 Benchmark Driver")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight", action="store_true", help="Fail-closed Ordewell v0.13.1 prerequisite check")
    mode.add_argument("--dry-run", action="store_true", help="Model-free sandbox + external StageGateGuard dry-run")
    mode.add_argument("--run", action="store_true", help="Fail-closed live run placeholder (BLOCKED_NOT_INTEGRATED)")
    parser.add_argument("--git-bin", default=None, help="Path to isolated git >= 2.38 binary")
    parser.add_argument("--ordewell-bin", default=None, help="Path to isolated ordewell v0.13.1 binary")
    parser.add_argument("--expected-starter-sha256", default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.preflight:
        report = run_preflight(
            git_bin=args.git_bin,
            ordewell_bin=args.ordewell_bin,
            expected_starter_sha256=args.expected_starter_sha256,
        )
    elif args.dry_run:
        report = execute_dry_run()
    else:
        report = execute_live_run_stub()

    output = json.dumps(report, indent=2)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(output + "\n", encoding="utf-8")
    print(output)
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
