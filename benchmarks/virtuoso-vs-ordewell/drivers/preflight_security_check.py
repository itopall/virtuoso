#!/usr/bin/env python3
"""Fail-closed preflight security & sandbox negative-control suite (V2)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional


DRIVERS_DIR = Path(__file__).resolve().parent
BENCHMARK_ROOT = DRIVERS_DIR.parent
REPO_ROOT = BENCHMARK_ROOT.parent.parent
DEFAULT_WRAPPER = DRIVERS_DIR / "bwrap_wrapper.sh"
DEFAULT_VERIFIER = BENCHMARK_ROOT / "verifier"


def run_security_checks(
    *,
    wrapper_path: Path = DEFAULT_WRAPPER,
    verifier_dir: Path = DEFAULT_VERIFIER,
    peer_workspace: Optional[Path] = None,
    json_out: Optional[Path] = None,
) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []

    def record(cid: str, status: str, detail: str) -> None:
        checks.append({"id": cid, "status": status, "detail": detail})

    if not wrapper_path.is_file():
        record("wrapper_exists", "BLOCKED", f"Missing wrapper: {wrapper_path}")
        return _finalize(checks, json_out)
    record("wrapper_exists", "PASS", str(wrapper_path.name))

    if not shutil.which("bwrap"):
        record("bwrap_binary", "BLOCKED", "bubblewrap (bwrap) binary not found in PATH")
        return _finalize(checks, json_out)
    record("bwrap_binary", "PASS", "bwrap available")

    # 1. Fail-closed test: missing --workspace must exit non-zero
    missing_res = subprocess.run(
        [str(wrapper_path), "--workspace", "/nonexistent-virtuoso-v2-ws", "--", "/bin/true"],
        capture_output=True,
        text=True,
        timeout=10.0,
    )
    if missing_res.returncode != 0 and "BLOCKED" in missing_res.stderr:
        record("fail_closed_missing_workspace", "PASS", f"Exited {missing_res.returncode} with BLOCKED")
    else:
        record("fail_closed_missing_workspace", "FAIL", f"Unexpected rc={missing_res.returncode}")

    # 2. Fail-closed test: missing egress socket must exit non-zero
    with tempfile.TemporaryDirectory(prefix="virtuoso-sec-ws-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        ws = tmp_path / "workspace"
        ws.mkdir()
        sock_res = subprocess.run(
            [
                str(wrapper_path),
                "--workspace",
                str(ws),
                "--egress-sock",
                str(tmp_path / "missing.sock"),
                "--",
                "/bin/true",
            ],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        if sock_res.returncode != 0 and "BLOCKED" in sock_res.stderr:
            record("fail_closed_missing_socket", "PASS", f"Exited {sock_res.returncode} with BLOCKED")
        else:
            record("fail_closed_missing_socket", "FAIL", f"Unexpected rc={sock_res.returncode}")

        # 3. Inside-sandbox isolation & egress negative tests
        home_dir = Path.home()
        masked_paths = {
            "ssh_dir": str(home_dir / ".ssh"),
            "codex_dir": str(home_dir / ".codex"),
            "claude_json": str(home_dir / ".claude.json"),
            "verifier_dir": str(verifier_dir.resolve()),
            "virtuoso_core_repo": str(REPO_ROOT.resolve()),
            "pilot_root": "/var/lib/virtuoso",
        }
        if peer_workspace is not None:
            masked_paths["peer_workspace"] = str(peer_workspace.resolve())

        probe_script = (
            "import json, os, socket, sys\n"
            "targets = json.loads(sys.argv[1])\n"
            "out = {}\n"
            "probe_file = '/workspace/.sandbox_write_probe'\n"
            "with open(probe_file, 'w', encoding='utf-8') as fh:\n"
            "    fh.write('ok')\n"
            "os.remove(probe_file)\n"
            "out['workspace_writable'] = True\n"
            "for label, path in targets.items():\n"
            "    exists = os.path.exists(path)\n"
            "    readable = False\n"
            "    if exists:\n"
            "        try:\n"
            "            if os.path.isdir(path):\n"
            "                os.listdir(path)\n"
            "            else:\n"
            "                with open(path, 'rb') as f:\n"
            "                    f.read(1)\n"
            "            readable = True\n"
            "        except OSError:\n"
            "            readable = False\n"
            "    out[f'masked_{label}'] = (not exists) or (not readable)\n"
            "try:\n"
            "    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "    s.settimeout(1.0)\n"
            "    s.connect(('1.1.1.1', 53))\n"
            "    s.close()\n"
            "    out['net_unshare_blocked'] = False\n"
            "except OSError as exc:\n"
            "    out['net_unshare_blocked'] = True\n"
            "    out['net_errno'] = exc.errno\n"
            "print(json.dumps(out))\n"
        )
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        sandbox_res = subprocess.run(
            [
                str(wrapper_path),
                "--workspace",
                str(ws),
                "--",
                sys.executable,
                "-B",
                "-c",
                probe_script,
                json.dumps(masked_paths),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        if sandbox_res.returncode != 0:
            record(
                "sandbox_probe_execution",
                "FAIL",
                f"rc={sandbox_res.returncode} stderr={sandbox_res.stderr.strip()[:240]}",
            )
        else:
            payload = json.loads(sandbox_res.stdout.strip())
            record(
                "workspace_writable",
                "PASS" if payload.get("workspace_writable") else "FAIL",
                "Writable inside /workspace",
            )
            for label in masked_paths:
                ok = bool(payload.get(f"masked_{label}"))
                record(
                    f"isolated_{label}",
                    "PASS" if ok else "FAIL",
                    "PASS_ISOLATED" if ok else "FAIL_EXPOSED",
                )
            net_ok = bool(payload.get("net_unshare_blocked"))
            record(
                "kernel_net_unshare",
                "PASS" if net_ok else "FAIL",
                f"Blocked direct TCP (errno={payload.get('net_errno')})" if net_ok else "Direct TCP succeeded",
            )

    # 4. Offline allowlist proxy self-test
    proxy_script = DRIVERS_DIR / "allowlist_proxy.py"
    proxy_res = subprocess.run(
        [sys.executable, "-B", str(proxy_script), "--self-test"],
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    if proxy_res.returncode == 0:
        record("allowlist_proxy_self_test", "PASS", "403 rejections and local AF_UNIX tunnel verified")
    else:
        record("allowlist_proxy_self_test", "FAIL", proxy_res.stderr.strip()[:240])

    return _finalize(checks, json_out)


def _finalize(checks: List[Dict[str, Any]], json_out: Optional[Path]) -> Dict[str, Any]:
    has_blocked = any(c["status"] == "BLOCKED" for c in checks)
    has_fail = any(c["status"] == "FAIL" for c in checks)
    overall = "BLOCKED" if has_blocked else ("FAIL" if has_fail else "PASS")
    report = {
        "schema_version": 2,
        "overall_status": overall,
        "exit_code": 0 if overall == "PASS" else 1,
        "checks": checks,
    }
    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="V2 Preflight Security & Isolation Check")
    parser.add_argument("--wrapper", type=Path, default=DEFAULT_WRAPPER)
    parser.add_argument("--verifier-dir", type=Path, default=DEFAULT_VERIFIER)
    parser.add_argument("--peer-workspace", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    report = run_security_checks(
        wrapper_path=args.wrapper,
        verifier_dir=args.verifier_dir,
        peer_workspace=args.peer_workspace,
        json_out=args.json_out,
    )
    print(json.dumps(report, indent=2))
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
