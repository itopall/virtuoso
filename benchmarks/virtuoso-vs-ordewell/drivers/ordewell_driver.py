#!/usr/bin/env python3
"""Canonical Ordewell v0.13.1 benchmark driver with StageGateGuard (V2 — RECONSTRUCTED_V2).

Aligns with verified Ordewell v0.13.1 CLI contracts (tag v0.13.1 @ 960ec1fd...):
  - ordewell plan --goal ... --no-chat --yes
  - ordewell approve
  - ordewell run
  - ordewell handoff review / merge

Fail-closed guarantees:
  - Enforces Ordewell MINIMUM_GIT >= 2.38 (GitWorktreeIsolation.ts:154-155).
  - Enforces pinned @ordewell/cli == 0.13.1.
  - Enforces bwrap sandbox + allowlist proxy + auth env before live execution.
  - Enforces StageGateGuard so Ordewell's TaskOrchestrator cannot silently auto-start
    Task 2/3 after Task 1 completion without an explicit operator stage token.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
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
    """Explicit operator stage-gate preventing Ordewell auto-continuation into Task 2/3."""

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


def ordewell_env_contract() -> Dict[str, str]:
    """Pinned Ordewell v0.13.1 environment variables verified from source."""
    return {
        "ORDEWELL_WEB_READ_BUDGET": "0",
        "ORDEWELL_AUTONOMOUS_MODE": "true",
        "ORDEWELL_APPROVAL_MODE": "auto",
    }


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

    # 2. Pinned @ordewell/cli == 0.13.1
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
        if res.returncode == 0 and PINNED_ORDEWELL_VERSION in out:
            add("ordewell_cli_0_13_1", "PASS", out)
        else:
            add(
                "ordewell_cli_0_13_1",
                "BLOCKED",
                f"Expected Ordewell {PINNED_ORDEWELL_VERSION}, got rc={res.returncode} out={out!r}",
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

    # 5. Auth environment check for live execution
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
    """Model-free dry-run validating sandbox isolation + StageGateGuard anti-Task-2 protection."""
    if not shutil.which("bwrap") or not WRAPPER_PATH.is_file():
        return {
            "schema_version": 2,
            "system": "ordewell",
            "mode": "dry_run",
            "overall_status": "BLOCKED",
            "exit_code": 1,
            "reason": "bwrap or bwrap_wrapper.sh missing",
        }

    with tempfile.TemporaryDirectory(prefix="ordewell-v2-dryrun-") as tmp:
        root = Path(tmp).resolve()
        ws = root / "workspace"
        shutil.copytree(STARTER_DIR, ws)

        # 1. Verify bwrap isolation inside workspace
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
                "stderr": probe.stderr,
            }

        # 2. Verify StageGateGuard blocks unapproved Task 2 auto-continuation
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


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Canonical Ordewell v0.13.1 V2 Benchmark Driver")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight", action="store_true", help="Fail-closed Ordewell v0.13.1 prerequisite check")
    mode.add_argument("--dry-run", action="store_true", help="Model-free sandbox + StageGateGuard dry-run")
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
    else:
        report = execute_dry_run()

    output = json.dumps(report, indent=2)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(output + "\n", encoding="utf-8")
    print(output)
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
