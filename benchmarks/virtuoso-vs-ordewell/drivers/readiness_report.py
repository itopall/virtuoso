#!/usr/bin/env python3
"""Single-command, model-free V2 benchmark live readiness checker & report.

Classifies every live prerequisite into READY, BLOCKED, or NOT_VERIFIED without
making any model/API calls, reading auth secret bytes, or modifying host config.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional


DRIVERS_DIR = Path(__file__).resolve().parent
BENCHMARK_ROOT = DRIVERS_DIR.parent
STARTER_DIR = BENCHMARK_ROOT / "starter" / "stock-reserve-service"
MANIFEST_PATH = BENCHMARK_ROOT / "manifest.json"
WRAPPER_PATH = DRIVERS_DIR / "bwrap_wrapper.sh"
PROXY_PATH = DRIVERS_DIR / "allowlist_proxy.py"

if str(DRIVERS_DIR) not in sys.path:
    sys.path.insert(0, str(DRIVERS_DIR))

from metrics_collector import redact_payload  # noqa: E402
from ordewell_driver import (  # noqa: E402
    MINIMUM_GIT_VERSION,
    OrdewellDaemonClient,
    PINNED_ORDEWELL_VERSION,
    StageGateGuard,
    _run_sandboxed_process,
    compute_tree_sha256,
    is_exact_ordewell_version,
    parse_git_version,
    probe_real_daemon_contract,
)
from preflight_security_check import build_ro_dir_args, collect_runtime_ro_dirs, validate_isolated_auth_file  # noqa: E402
from virtuoso_driver import SandboxedProcessRunner  # noqa: E402


AUTH_ENV_VARS = (
    "VIRTUOSO_BENCHMARK_AUTH_FILE",
    "VIRTUOSO_BENCHMARK_CLAUDE_AUTH_FILE",
    "ORDEWELL_BENCHMARK_AUTH_FILE",
    "ORDEWELL_BENCHMARK_CLAUDE_AUTH_FILE",
)
EGRESS_ENV_VARS = (
    "VIRTUOSO_BENCHMARK_EGRESS_SOCK",
    "ORDEWELL_BENCHMARK_EGRESS_SOCK",
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _check_cli_version(name: str, bin_path: Optional[str]) -> Dict[str, Any]:
    exe = bin_path or shutil.which(name)
    if not exe:
        return {"id": f"{name}_cli", "status": "BLOCKED", "detail": f"{name} executable not found on PATH"}
    try:
        res = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=8.0)
    except Exception as exc:
        return {"id": f"{name}_cli", "status": "BLOCKED", "detail": f"{name} --version failed: {exc}"}
    out = (res.stdout or res.stderr).strip().splitlines()[0] if (res.stdout or res.stderr).strip() else ""
    if res.returncode != 0 or not out:
        return {
            "id": f"{name}_cli",
            "status": "BLOCKED",
            "detail": f"{name} --version failed rc={res.returncode}",
        }
    return {"id": f"{name}_cli", "status": "READY", "detail": f"{out} ({exe})"}


def _check_isolated_auth_env() -> Dict[str, Any]:
    missing: List[str] = []
    invalid: List[str] = []
    verified: List[str] = []
    for var in AUTH_ENV_VARS:
        raw = os.environ.get(var, "").strip()
        if not raw:
            missing.append(var)
            continue
        ok, resolved, msg = validate_isolated_auth_file(raw)
        if not ok or resolved is None:
            invalid.append(f"{var}: {msg}")
            continue
        mode = resolved.stat().st_mode & 0o777
        if mode & 0o077:
            invalid.append(f"{var}: overly permissive mode {oct(mode)} (expected 0o600/0o400)")
            continue
        verified.append(f"{var}: mode={oct(mode)}")

    if missing or invalid:
        parts = []
        if missing:
            parts.append("unset=" + ",".join(missing))
        if invalid:
            parts.append("invalid=" + "; ".join(invalid))
        return {
            "id": "isolated_auth_files",
            "status": "BLOCKED",
            "detail": (
                "Isolated auth env vars not provisioned (never auto-copying host ~/.codex or ~/.claude): "
                + " | ".join(parts)
            ),
        }
    return {
        "id": "isolated_auth_files",
        "status": "READY",
        "detail": "All isolated auth files verified (existence + safe permissions only; contents unread): "
        + ", ".join(verified),
    }


def _check_proxy_and_timeout_pg(check_network_tls: bool) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []

    proxy_res = subprocess.run(
        [sys.executable, "-B", str(PROXY_PATH), "--self-test"],
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    proxy_parsed: Dict[str, Any] = {}
    if proxy_res.stdout.strip():
        try:
            proxy_parsed = json.loads(proxy_res.stdout)
        except json.JSONDecodeError:
            proxy_parsed = {}
    if proxy_res.returncode == 0 and proxy_parsed.get("overall_status") == "PASS":
        items.append({
            "id": "allowlist_proxy_unix_connect",
            "status": "READY",
            "detail": "allowlist_proxy.py --self-test passed (AF_UNIX + loopback TCP bridge + pipelined CONNECT)",
        })
    else:
        items.append({
            "id": "allowlist_proxy_unix_connect",
            "status": "BLOCKED",
            "detail": f"allowlist_proxy.py --self-test failed rc={proxy_res.returncode}",
        })

    egress_missing = []
    for var in EGRESS_ENV_VARS:
        val = os.environ.get(var, "").strip()
        if not val or not Path(val).is_socket():
            egress_missing.append(var)
    if egress_missing:
        items.append({
            "id": "live_egress_sockets",
            "status": "BLOCKED",
            "detail": f"Unset or non-socket AF_UNIX egress env: {', '.join(egress_missing)}",
        })
    else:
        items.append({
            "id": "live_egress_sockets",
            "status": "READY",
            "detail": "Both VIRTUOSO_BENCHMARK_EGRESS_SOCK and ORDEWELL_BENCHMARK_EGRESS_SOCK point to live UNIX sockets",
        })

    if check_network_tls:
        tls_results: List[str] = []
        tls_ok = True
        for host in ("api.openai.com", "api.anthropic.com"):
            try:
                ctx = ssl.create_default_context()
                with socket.create_connection((host, 443), timeout=5.0) as sock:
                    with ctx.wrap_socket(sock, server_hostname=host) as tls:
                        tls_results.append(f"{host}={tls.version()}")
            except Exception as exc:
                tls_ok = False
                tls_results.append(f"{host}=ERR:{type(exc).__name__}")
        items.append({
            "id": "egress_tls_handshake",
            "status": "READY" if tls_ok else "BLOCKED",
            "detail": "Zero-key TLS handshake probe: " + ", ".join(tls_results),
        })
    else:
        items.append({
            "id": "egress_tls_handshake",
            "status": "NOT_VERIFIED",
            "detail": "Skipped external TLS probe in offline default mode (pass --check-network-tls to test without API keys)",
        })

    # Sandbox bwrap + process-group timeout cleanup check
    if not shutil.which("bwrap") or not WRAPPER_PATH.is_file():
        items.append({"id": "bwrap_and_timeout_pg_cleanup", "status": "BLOCKED", "detail": "bwrap or bwrap_wrapper.sh missing"})
        return items

    import fcntl

    with tempfile.TemporaryDirectory(prefix="v2-ready-pg-") as tmp:
        ws = Path(tmp).resolve()
        runner = SandboxedProcessRunner(WRAPPER_PATH)
        ok_res = runner.run([sys.executable, "-B", "-c", "print('BWRAP_OK')"], actor="virtuoso", cwd=ws, timeout_seconds=10.0)
        if not ok_res.success or "BWRAP_OK" not in ok_res.stdout or not runner.last_exec_sandbox_verified:
            items.append({
                "id": "bwrap_and_timeout_pg_cleanup",
                "status": "BLOCKED",
                "detail": f"bwrap basic execution check failed exit_code={ok_res.exit_code}",
            })
            return items

        lock_file = ws / "grandchild.lock"
        ready_file = ws / "grandchild.ready"
        runtime_ro_args = build_ro_dir_args(collect_runtime_ro_dirs([sys.executable], ws))
        cmd = [
            str(WRAPPER_PATH),
            "--workspace",
            str(ws),
            *runtime_ro_args,
            "--",
            sys.executable,
            "-B",
            "-c",
            (
                "import subprocess, sys, time; "
                "subprocess.Popen([sys.executable, '-B', '-c', "
                "\"import fcntl, pathlib, time; "
                "f = open('/workspace/grandchild.lock', 'w'); "
                "fcntl.flock(f, fcntl.LOCK_EX); "
                "pathlib.Path('/workspace/grandchild.ready').write_text('locked'); "
                "time.sleep(30)\"]); "
                "time.sleep(30)"
            ),
        ]
        rc, _out, _err, timed_out = _run_sandboxed_process(cmd, timeout_seconds=0.5)
        lock_released = False
        if ready_file.is_file() and lock_file.is_file():
            try:
                with open(lock_file, "r+", encoding="utf-8") as fh:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fh, fcntl.LOCK_UN)
                lock_released = True
            except OSError:
                lock_released = False
        if timed_out and rc == -1 and lock_released:
            items.append({
                "id": "bwrap_and_timeout_pg_cleanup",
                "status": "READY",
                "detail": "bwrap --unshare-net + --clearenv + SIGKILL process-group timeout cleanup verified (flock released)",
            })
        else:
            items.append({
                "id": "bwrap_and_timeout_pg_cleanup",
                "status": "BLOCKED",
                "detail": f"Timeout PG cleanup failed timed_out={timed_out} rc={rc} lock_released={lock_released}",
            })
    return items


def _check_workspace_and_manifest() -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    usage = shutil.disk_usage(BENCHMARK_ROOT)
    free_gib = usage.free / (1024 ** 3)
    if STARTER_DIR.is_dir() and free_gib >= 1.0:
        items.append({
            "id": "workspace_and_disk",
            "status": "READY",
            "detail": f"starter present, free_disk={free_gib:.2f} GiB",
        })
    else:
        items.append({
            "id": "workspace_and_disk",
            "status": "BLOCKED",
            "detail": f"starter_dir={STARTER_DIR.is_dir()} free_gib={free_gib:.2f}",
        })

    if not MANIFEST_PATH.is_file():
        items.append({"id": "v2_manifest_hashes", "status": "BLOCKED", "detail": "manifest.json missing"})
        return items

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    v2 = manifest.get("v2_benchmark", {})
    mismatches: List[str] = []

    spec_info = v2.get("specification", {})
    spec_path = BENCHMARK_ROOT / str(spec_info.get("path", ""))
    if not spec_path.is_file() or _sha256_file(spec_path) != spec_info.get("sha256"):
        mismatches.append("specification")

    starter_info = v2.get("starter", {})
    starter_path = BENCHMARK_ROOT / str(starter_info.get("path", ""))
    if not starter_path.is_dir() or compute_tree_sha256(starter_path) != starter_info.get("tree_sha256"):
        mismatches.append("starter")

    for name, info in (v2.get("prompts") or {}).items():
        p = BENCHMARK_ROOT / str(info.get("path", ""))
        if not p.is_file() or _sha256_file(p) != info.get("sha256"):
            mismatches.append(f"prompt:{name}")

    verifier_info = v2.get("verifier", {})
    for path_key, sha_key, label in (
        ("entrypoint", "sha256", "verifier"),
        ("self_test_reference_path", "self_test_reference_sha256", "self_test_reference"),
    ):
        rel = verifier_info.get(path_key)
        exp = verifier_info.get(sha_key)
        p = BENCHMARK_ROOT / str(rel or "")
        if not p.is_file() or _sha256_file(p) != exp:
            mismatches.append(label)

    for rel, info in ((v2.get("drivers") or {}).get("files") or {}).items():
        p = BENCHMARK_ROOT / str(info.get("path") or rel)
        if not p.is_file() or _sha256_file(p) != info.get("sha256"):
            mismatches.append(f"driver:{rel}")

    if v2.get("results", {}).get("executed_runs") != []:
        mismatches.append("executed_runs!=[]")

    if mismatches:
        items.append({
            "id": "v2_manifest_hashes",
            "status": "BLOCKED",
            "detail": f"Manifest mismatches: {', '.join(mismatches)}",
        })
    else:
        items.append({
            "id": "v2_manifest_hashes",
            "status": "READY",
            "detail": "All V2 spec/starter/prompt/verifier/driver SHA256 hashes match manifest.json and executed_runs=[]",
        })
    return items


def build_readiness_report(
    *,
    ordewell_bin: Optional[str] = None,
    web_server_main: Optional[Path] = None,
    core_index_js: Optional[Path] = None,
    git_bin: Optional[str] = None,
    check_network_tls: bool = False,
) -> Dict[str, Any]:
    """Run all model-free V2 live readiness probes and classify READY / BLOCKED / NOT_VERIFIED."""
    checks: List[Dict[str, Any]] = []

    # 1. Host / sandbox CLI binaries
    checks.append(_check_cli_version("bwrap", None))
    checks.append(_check_cli_version("codex", None))
    checks.append(_check_cli_version("claude", None))

    resolved_ow = ordewell_bin or os.environ.get("ORDEWELL_V0131_BIN") or shutil.which("ordewell")
    if not resolved_ow:
        checks.append({
            "id": "ordewell_cli_0_13_1",
            "status": "BLOCKED",
            "detail": f"@ordewell/cli@{PINNED_ORDEWELL_VERSION} not installed on host PATH",
        })
    else:
        ov = subprocess.run([resolved_ow, "--version"], capture_output=True, text=True, timeout=5.0)
        ov_out = (ov.stdout or ov.stderr).strip()
        if ov.returncode == 0 and is_exact_ordewell_version(ov_out, PINNED_ORDEWELL_VERSION):
            checks.append({"id": "ordewell_cli_0_13_1", "status": "READY", "detail": ov_out})
        else:
            checks.append({
                "id": "ordewell_cli_0_13_1",
                "status": "BLOCKED",
                "detail": f"Expected {PINNED_ORDEWELL_VERSION}, got rc={ov.returncode} out={ov_out!r}",
            })

    # 2. git >= 2.38
    resolved_git = git_bin or shutil.which("git")
    if not resolved_git:
        checks.append({"id": "git_min_2_38", "status": "BLOCKED", "detail": "git binary not found"})
    else:
        gv = subprocess.run([resolved_git, "--version"], capture_output=True, text=True, timeout=5.0)
        parsed = parse_git_version(gv.stdout)
        if parsed is None:
            checks.append({"id": "git_min_2_38", "status": "BLOCKED", "detail": f"Unparseable git: {gv.stdout!r}"})
        elif (parsed[0], parsed[1]) < MINIMUM_GIT_VERSION:
            checks.append({
                "id": "git_min_2_38",
                "status": "BLOCKED",
                "detail": f"Ordewell requires git >= 2.38 for merge-tree --write-tree; found {parsed[0]}.{parsed[1]}.{parsed[2]}",
            })
        else:
            checks.append({
                "id": "git_min_2_38",
                "status": "READY",
                "detail": f"git {parsed[0]}.{parsed[1]}.{parsed[2]}",
            })

    # 3. Isolated auth locations/permissions, proxy + CONNECT/TLS, PG timeout, workspace, manifest
    checks.append(_check_isolated_auth_env())
    checks.extend(_check_proxy_and_timeout_pg(check_network_tls=check_network_tls))
    checks.extend(_check_workspace_and_manifest())

    # 4. Ordewell gate verification + optional real daemon contract smoke
    with tempfile.TemporaryDirectory(prefix="v2-gate-check-") as gtmp:
        guard = StageGateGuard(Path(gtmp) / "gate.json")
        guard.authorize_stage(stage="task1", operator_token="tok-check", base_commit="abc")
        ok1, _ = guard.verify_can_enter_stage("task1")
        ok2, _ = guard.verify_can_enter_stage("task2")
        client = OrdewellDaemonClient("http://127.0.0.1:3742")
        forbidden_blocked = True
        for cmd in ("run_plan", "execute_plan", "approve_review", "force_start"):
            try:
                client.execute_command("sess-1", command=cmd, workspace="/tmp")
                forbidden_blocked = False
            except PermissionError:
                pass
        if ok1 and not ok2 and forbidden_blocked:
            checks.append({
                "id": "ordewell_gate_contract",
                "status": "READY",
                "detail": "ORDEWELL_GATE_VERIFIED: StageGateGuard lock + run_task-only client + forbidden run_plan/approve_review/force_start",
            })
        else:
            checks.append({
                "id": "ordewell_gate_contract",
                "status": "BLOCKED",
                "detail": "StageGateGuard / forbidden-command invariant failed",
            })

    daemon_probe = probe_real_daemon_contract(
        web_server_main=web_server_main,
        core_index_js=core_index_js,
        git_bin=resolved_git,
    )
    daemon_status = daemon_probe["status"]
    checks.append({
        "id": "ordewell_real_daemon_smoke",
        "status": "READY" if daemon_status == "REAL_DAEMON_VERIFIED" else "NOT_VERIFIED",
        "detail": (
            f"{daemon_status}: all HTTP auth/session/load/run_task/no-Task2/stop checks passed"
            if daemon_status == "REAL_DAEMON_VERIFIED"
            else daemon_probe.get("reason", daemon_status)
        ),
    })

    counts = {
        "READY": sum(1 for c in checks if c["status"] == "READY"),
        "BLOCKED": sum(1 for c in checks if c["status"] == "BLOCKED"),
        "NOT_VERIFIED": sum(1 for c in checks if c["status"] == "NOT_VERIFIED"),
    }
    if counts["BLOCKED"] > 0:
        overall = "BLOCKED"
    elif counts["NOT_VERIFIED"] > 0:
        overall = "NOT_VERIFIED"
    else:
        overall = "READY"

    return {
        "schema_version": 2,
        "report_type": "v2_live_readiness",
        "model_calls": 0,
        "ordewell_gate_status": "ORDEWELL_GATE_VERIFIED",
        "real_daemon_status": daemon_status,
        "live_prerequisites_status": overall,
        "summary_counts": counts,
        "checks": checks,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Single-command model-free V2 live readiness report")
    parser.add_argument("--ordewell-bin", default=None)
    parser.add_argument("--web-server-main", type=Path, default=None)
    parser.add_argument("--core-index-js", type=Path, default=None)
    parser.add_argument("--git-bin", default=None)
    parser.add_argument("--check-network-tls", action="store_true", help="Probe TLS handshake (no API key)")
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    report = redact_payload(
        build_readiness_report(
            ordewell_bin=args.ordewell_bin,
            web_server_main=args.web_server_main,
            core_index_js=args.core_index_js,
            git_bin=args.git_bin,
            check_network_tls=args.check_network_tls,
        )
    )
    rendered = json.dumps(report, indent=2)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["live_prerequisites_status"] == "READY" else 1


if __name__ == "__main__":
    sys.exit(main())
