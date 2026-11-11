#!/usr/bin/env python3
"""Fail-closed preflight security & sandbox negative-control suite (V2)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple


DRIVERS_DIR = Path(__file__).resolve().parent
BENCHMARK_ROOT = DRIVERS_DIR.parent
REPO_ROOT = BENCHMARK_ROOT.parent.parent
DEFAULT_WRAPPER = DRIVERS_DIR / "bwrap_wrapper.sh"
DEFAULT_VERIFIER = BENCHMARK_ROOT / "verifier"

_SYSTEM_RO_PREFIXES = ("/usr", "/bin", "/lib", "/lib64")
_FORBIDDEN_RO_EXACT = frozenset(
    {"/", "/home", "/tmp", "/var", "/run", "/etc", "/opt", "/root", "/boot", "/dev", "/proc", "/sys", "/mnt", "/media"}
)
_FORBIDDEN_HOME_DOTDIRS = (".ssh", ".codex", ".claude", ".gnupg", ".aws", ".kube", ".docker")
_FORBIDDEN_HOME_DOTFILES = (".claude.json", ".netrc", ".npmrc")


def _is_under_prefix(path: Path, prefix: str) -> bool:
    s = str(path)
    return s == prefix or s.startswith(prefix + "/")


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def is_forbidden_ro_dir(
    resolved: Path,
    ws_resolved: Optional[Path] = None,
    home_abs: Optional[Path] = None,
) -> bool:
    """Return True if resolved directory must never be mounted via --ro-dir."""
    s = str(resolved)
    if s in _FORBIDDEN_RO_EXACT:
        return True
    if any(_is_under_prefix(resolved, p) for p in ("/etc", "/root", "/boot", "/dev", "/proc", "/sys", "/var/lib/virtuoso")):
        return True
    if ws_resolved is not None and (resolved == ws_resolved or _is_within(ws_resolved, resolved)):
        return True
    home = home_abs or Path.home().resolve()
    if resolved == home:
        return True
    for dot in _FORBIDDEN_HOME_DOTDIRS:
        if _is_within(resolved, home / dot):
            return True
    return False


def validate_isolated_auth_file(
    raw_path: str | Path,
    *,
    workspace: Optional[Path] = None,
) -> Tuple[bool, Optional[Path], str]:
    """Verify isolated auth file exists, is not a symlink, and resides outside host credentials/system paths."""
    raw_str = str(raw_path).strip()
    if not raw_str:
        return False, None, "Empty isolated auth file path"
    candidate = Path(raw_str)
    if candidate.is_symlink():
        return False, None, f"BLOCKED: isolated auth file must not be a symlink: {raw_str}"
    if not candidate.exists():
        return False, None, f"Isolated auth file not found: {raw_str}"
    resolved = candidate.resolve()
    if not resolved.is_file():
        return False, None, f"Isolated auth file is not a regular file: {resolved}"

    if workspace is not None and _is_within(resolved, workspace.resolve()):
        return False, None, f"BLOCKED: isolated auth file must not reside inside workspace: {resolved}"

    for sys_prefix in ("/etc", "/var/lib/virtuoso", "/root", "/proc", "/sys", "/dev", "/usr", "/bin", "/lib", "/lib64"):
        if _is_under_prefix(resolved, sys_prefix):
            return False, None, f"BLOCKED: isolated auth file in forbidden system path: {resolved}"

    home = Path.home().resolve()
    for dot in _FORBIDDEN_HOME_DOTDIRS:
        if _is_within(resolved, home / dot):
            return False, None, f"BLOCKED: isolated auth file must reside outside host {dot}: {resolved}"
    for dotfile in _FORBIDDEN_HOME_DOTFILES:
        if resolved == (home / dotfile):
            return False, None, f"BLOCKED: isolated auth file must not be host {dotfile}: {resolved}"

    return True, resolved, "Isolated auth file verified"


def _looks_like_runtime_prefix(prefix: Path) -> bool:
    """True when prefix is a narrow Python/Node/venv/pyenv/conda runtime root."""
    if (prefix / "pyvenv.cfg").is_file() or (prefix / "conda-meta").is_dir():
        return True
    lib_dir = prefix / "lib"
    if lib_dir.is_dir():
        if (lib_dir / "node_modules").is_dir() or (prefix / "include" / "node").is_dir():
            return True
        try:
            for entry in lib_dir.iterdir():
                if entry.name.startswith(("python", "libpython", "libnode")):
                    return True
        except OSError:
            return False
    return False


def _parse_shebang_interpreters(exe_path: Path) -> List[Path]:
    """Extract interpreter path(s) from a script shebang if present."""
    if not exe_path.is_file():
        return []
    try:
        with exe_path.open("rb") as fh:
            head = fh.read(256)
    except OSError:
        return []
    if not head.startswith(b"#!"):
        return []
    first_line = head.splitlines()[0][2:].decode("utf-8", errors="ignore").strip()
    if not first_line:
        return []
    try:
        tokens = shlex.split(first_line)
    except ValueError:
        tokens = first_line.split()
    if not tokens:
        return []
    interp = Path(tokens[0])
    out: List[Path] = [interp]
    if interp.name == "env":
        for tok in tokens[1:]:
            if tok.startswith("-"):
                continue
            found = shutil.which(tok)
            if found:
                out.append(Path(found))
            if tok.startswith("python"):
                out.append(Path(sys.executable))
            break
    return out


def collect_runtime_ro_dirs(
    argv: Sequence[str],
    ws: Path,
    *,
    extra_ro_dirs: Sequence[Path] = (),
    include_node: bool = False,
    include_sys_executable: bool = True,
) -> List[Path]:
    """Collect narrow, safe non-/usr runtime directories (venv/pyenv/conda/hostedtoolcache/Node/shebang)."""
    ws_resolved = Path(ws).resolve()
    home_abs = Path.home().resolve()
    seen: set[Path] = set()
    ordered: List[Path] = []

    def _maybe_add(candidate: Path) -> None:
        try:
            resolved = candidate.resolve()
        except OSError:
            return
        if resolved in seen or not resolved.is_dir():
            return
        if any(_is_under_prefix(resolved, p) for p in _SYSTEM_RO_PREFIXES):
            return
        if _is_within(resolved, ws_resolved):
            return
        if is_forbidden_ro_dir(resolved, ws_resolved=ws_resolved, home_abs=home_abs):
            return
        seen.add(resolved)
        ordered.append(resolved)

    def _add_exe_and_runtime(exe_candidate: Path, *, inspect_shebang: bool = False) -> None:
        variants: List[Path] = [exe_candidate]
        try:
            resolved_exe = exe_candidate.resolve()
            if resolved_exe != exe_candidate:
                variants.append(resolved_exe)
        except OSError:
            resolved_exe = exe_candidate

        for variant in variants:
            parent = variant.parent
            if not parent.is_dir():
                continue
            if parent.name == "bin" and _looks_like_runtime_prefix(parent.parent):
                _maybe_add(parent.parent)
            else:
                _maybe_add(parent)

        if inspect_shebang:
            for interp in _parse_shebang_interpreters(resolved_exe):
                _add_exe_and_runtime(interp, inspect_shebang=False)

    for d in extra_ro_dirs:
        _maybe_add(Path(d))

    if argv:
        exe_raw = str(argv[0])
        exe_path: Optional[Path]
        if os.sep in exe_raw:
            exe_path = Path(exe_raw)
        else:
            located = shutil.which(exe_raw)
            exe_path = Path(located) if located else None
        if exe_path is not None and (exe_path.exists() or exe_path.is_symlink()):
            _add_exe_and_runtime(exe_path, inspect_shebang=True)

    if include_sys_executable and sys.executable:
        _add_exe_and_runtime(Path(sys.executable), inspect_shebang=False)

    if include_node:
        node_bin = shutil.which("node")
        if node_bin:
            _add_exe_and_runtime(Path(node_bin), inspect_shebang=False)

    return ordered


def build_ro_dir_args(ro_dirs: Sequence[Path]) -> List[str]:
    args: List[str] = []
    for d in ro_dirs:
        args.extend(["--ro-dir", str(d)])
    return args

_USERNS_BLOCKED_MARKERS = (
    "setting up uid map",
    "operation not permitted",
    "permission denied",
    "loopback",
    "unshare",
    "user namespace",
)


def _is_bwrap_unsupported(stderr: str) -> bool:
    low = stderr.lower()
    return any(marker in low for marker in _USERNS_BLOCKED_MARKERS)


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

        # 3. Inside-sandbox filesystem, env --clearenv, and network isolation negative tests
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

        sentinel_keys = [
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "SSH_AUTH_SOCK",
            "DBUS_SESSION_BUS_ADDRESS",
            "LD_LIBRARY_PATH",
            "LD_PRELOAD",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "VIRTUOSO_SENTINEL_SECRET",
        ]

        probe_script = (
            "import json, os, socket, sys\n"
            "targets = json.loads(sys.argv[1])\n"
            "sentinel_keys = json.loads(sys.argv[2])\n"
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
            "leaked_keys = [k for k in sentinel_keys if k in os.environ]\n"
            "path_val = os.environ.get('PATH', '')\n"
            "out['env_leaked_keys'] = leaked_keys\n"
            "out['host_path_leaked'] = '/tmp/sentinel-host-bin' in path_val\n"
            "out['sandbox_home_ok'] = os.environ.get('HOME') == '/tmp/sandbox-home'\n"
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
        env["OPENAI_API_KEY"] = "sentinel-openai-secret"
        env["ANTHROPIC_API_KEY"] = "sentinel-anthropic-secret"
        env["SSH_AUTH_SOCK"] = "/tmp/sentinel-ssh.sock"
        env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/tmp/sentinel-dbus"
        env["LD_LIBRARY_PATH"] = "/tmp/sentinel-ld"
        env["LD_PRELOAD"] = "/tmp/sentinel-preload.so"
        env["HTTP_PROXY"] = "http://127.0.0.1:9"
        env["HTTPS_PROXY"] = "http://127.0.0.1:9"
        env["VIRTUOSO_SENTINEL_SECRET"] = "sentinel-secret"
        env["PATH"] = f"/tmp/sentinel-host-bin:{env.get('PATH', '')}"

        runtime_ro_args = build_ro_dir_args(collect_runtime_ro_dirs([sys.executable], ws))

        sandbox_res = subprocess.run(
            [
                str(wrapper_path),
                "--workspace",
                str(ws),
                *runtime_ro_args,
                "--",
                sys.executable,
                "-B",
                "-c",
                probe_script,
                json.dumps(masked_paths),
                json.dumps(sentinel_keys),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        if sandbox_res.returncode != 0:
            full_err = sandbox_res.stderr.strip()
            status = "BLOCKED" if _is_bwrap_unsupported(full_err) else "FAIL"
            record(
                "sandbox_probe_execution",
                status,
                f"rc={sandbox_res.returncode} stderr={full_err[-240:]}",
            )
            if status == "BLOCKED":
                return _finalize(checks, json_out)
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
            leaked = payload.get("env_leaked_keys", [])
            host_path_leaked = bool(payload.get("host_path_leaked"))
            home_ok = bool(payload.get("sandbox_home_ok"))
            env_ok = (not leaked) and (not host_path_leaked) and home_ok
            record(
                "env_clearenv_isolation",
                "PASS" if env_ok else "FAIL",
                "No host sentinel env vars leaked"
                if env_ok
                else f"Leaked keys={leaked} host_path_leaked={host_path_leaked} home_ok={home_ok}",
            )
            net_ok = bool(payload.get("net_unshare_blocked"))
            record(
                "kernel_net_unshare",
                "PASS" if net_ok else "FAIL",
                f"Blocked direct TCP (errno={payload.get('net_errno')})" if net_ok else "Direct TCP succeeded",
            )

        # 4. Read-only probe workspace check (--ro-workspace)
        ro_probe_script = (
            "import json\n"
            "try:\n"
            "    with open('/workspace/.ro_probe', 'w', encoding='utf-8') as f:\n"
            "        f.write('bad')\n"
            "    print(json.dumps({'ro_enforced': False}))\n"
            "except OSError:\n"
            "    print(json.dumps({'ro_enforced': True}))\n"
        )
        ro_res = subprocess.run(
            [
                str(wrapper_path),
                "--workspace",
                str(ws),
                "--ro-workspace",
                *runtime_ro_args,
                "--",
                sys.executable,
                "-B",
                "-c",
                ro_probe_script,
            ],
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        if ro_res.returncode == 0 and json.loads(ro_res.stdout.strip()).get("ro_enforced"):
            record("ro_workspace_probe_enforced", "PASS", "--ro-workspace blocked writes in /workspace")
        else:
            record("ro_workspace_probe_enforced", "FAIL", f"rc={ro_res.returncode} out={ro_res.stdout.strip()}")

        # 5. End-to-end --unshare-net + --egress-sock loopback HTTPS_PROXY bridge check
        egress_ok, egress_detail = _verify_sandbox_egress_bridge(wrapper_path, ws, tmp_path)
        record("egress_bridge_isolation", "PASS" if egress_ok else "FAIL", egress_detail)

        # 6. Forbidden --ro-dir credential mounts must fail closed
        forbidden_candidates = [
            ("home_dir", home_dir),
            ("ssh_ro_dir", home_dir / ".ssh"),
            ("codex_ro_dir", home_dir / ".codex"),
            ("claude_ro_dir", home_dir / ".claude"),
            ("pilot_ro_dir", Path("/var/lib/virtuoso")),
        ]
        rejected_all = True
        rejection_details: List[str] = []
        for label, target in forbidden_candidates:
            if not target.exists():
                continue
            bad_res = subprocess.run(
                [str(wrapper_path), "--workspace", str(ws), "--ro-dir", str(target), "--", "/bin/true"],
                capture_output=True,
                text=True,
                timeout=10.0,
            )
            if bad_res.returncode == 0 or "BLOCKED" not in bad_res.stderr:
                rejected_all = False
                rejection_details.append(f"{label}:rc={bad_res.returncode}")
        record(
            "forbidden_ro_dir_rejected",
            "PASS" if rejected_all else "FAIL",
            "All forbidden host/credential --ro-dir mounts rejected fail-closed"
            if rejected_all
            else f"Unblocked mounts: {rejection_details}",
        )

        # 7. Isolated --codex-auth-file mounts read-only without exposing host ~/.codex
        iso_auth = tmp_path / "isolated_codex_auth.json"
        iso_auth.write_text('{"token": "isolated-only"}\n', encoding="utf-8")
        auth_probe = (
            "import json, os\n"
            "p = '/tmp/sandbox-home/.codex/auth.json'\n"
            "r = '/run/auth/codex-auth.json'\n"
            "ro_ok = False\n"
            "try:\n"
            "    open(p, 'w').write('x')\n"
            "except OSError:\n"
            "    ro_ok = True\n"
            "print(json.dumps({'codex_auth_present': os.path.isfile(p) and os.path.isfile(r), 'ro_ok': ro_ok}))\n"
        )
        auth_res = subprocess.run(
            [
                str(wrapper_path),
                "--workspace",
                str(ws),
                "--codex-auth-file",
                str(iso_auth),
                *runtime_ro_args,
                "--",
                sys.executable,
                "-B",
                "-c",
                auth_probe,
            ],
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        auth_ok = False
        if auth_res.returncode == 0:
            auth_payload = json.loads(auth_res.stdout.strip())
            auth_ok = bool(auth_payload.get("codex_auth_present") and auth_payload.get("ro_ok"))
        record(
            "isolated_auth_file_ro_mount",
            "PASS" if auth_ok else "FAIL",
            "Isolated --codex-auth-file mounted read-only at sandbox CODEX_HOME"
            if auth_ok
            else f"rc={auth_res.returncode} err={auth_res.stderr.strip()[:160]}",
        )

        # 7b. --workdir dot-dot traversal and workspace symlink escape must fail closed
        trav_res = subprocess.run(
            [str(wrapper_path), "--workspace", str(ws), "--workdir", "/workspace/../tmp", "--", "/bin/true"],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        ws_escape_link = ws / "escape_link"
        ws_escape_link.symlink_to("/tmp")
        ws_escape_res = subprocess.run(
            [str(wrapper_path), "--workspace", str(ws), "--workdir", "/workspace/escape_link", "--", "/bin/true"],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        ws_escape_link.unlink()
        workdir_ok = (
            trav_res.returncode != 0
            and "BLOCKED" in trav_res.stderr
            and ws_escape_res.returncode != 0
            and "BLOCKED" in ws_escape_res.stderr
        )
        record(
            "workdir_traversal_rejected",
            "PASS" if workdir_ok else "FAIL",
            "Rejected --workdir '..' traversal and symlink escape"
            if workdir_ok
            else f"trav_rc={trav_res.returncode} escape_rc={ws_escape_res.returncode}",
        )

        # 7c. Symlink --ro-dir and symlink --codex-auth-file escapes must fail closed
        ro_symlink = tmp_path / "sym_ro_home"
        ro_symlink.symlink_to(home_dir)
        sym_ro_res = subprocess.run(
            [str(wrapper_path), "--workspace", str(ws), "--ro-dir", str(ro_symlink), "--", "/bin/true"],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        auth_symlink = tmp_path / "sym_auth.json"
        auth_symlink.symlink_to(iso_auth)
        sym_auth_res = subprocess.run(
            [str(wrapper_path), "--workspace", str(ws), "--codex-auth-file", str(auth_symlink), "--", "/bin/true"],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        sym_ok = (
            sym_ro_res.returncode != 0
            and "BLOCKED" in sym_ro_res.stderr
            and sym_auth_res.returncode != 0
            and "BLOCKED" in sym_auth_res.stderr
        )
        record(
            "symlink_escape_rejected",
            "PASS" if sym_ok else "FAIL",
            "Rejected symlinked --ro-dir and --codex-auth-file escapes"
            if sym_ok
            else f"sym_ro_rc={sym_ro_res.returncode} sym_auth_rc={sym_auth_res.returncode}",
        )

    # 8. Offline allowlist proxy self-test
    proxy_script = DRIVERS_DIR / "allowlist_proxy.py"
    proxy_res = subprocess.run(
        [sys.executable, "-B", str(proxy_script), "--self-test"],
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    if proxy_res.returncode == 0:
        record("allowlist_proxy_self_test", "PASS", "403 rejections, pipelined TLS, and loopback bridge verified")
    else:
        record("allowlist_proxy_self_test", "FAIL", proxy_res.stderr.strip()[:240])

    return _finalize(checks, json_out)


def _verify_sandbox_egress_bridge(wrapper_path: Path, ws: Path, tmp_path: Path) -> tuple[bool, str]:
    echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    echo_srv.bind(("127.0.0.1", 0))
    echo_srv.listen(4)
    echo_port = int(echo_srv.getsockname()[1])
    stop_echo = threading.Event()

    def _echo_loop() -> None:
        echo_srv.settimeout(0.2)
        while not stop_echo.is_set():
            try:
                conn, _ = echo_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                data = conn.recv(4096)
                if data:
                    conn.sendall(b"BRIDGE_ECHO:" + data)

    echo_thread = threading.Thread(target=_echo_loop, daemon=True)
    echo_thread.start()

    sock_path = tmp_path / "egress.sock"
    proxy_proc = subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(DRIVERS_DIR / "allowlist_proxy.py"),
            "--socket",
            str(sock_path),
            "--allow",
            f"127.0.0.1:{echo_port}",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if proxy_proc.poll() is not None:
                _, err = proxy_proc.communicate(timeout=1.0)
                return False, f"allowlist_proxy exited early: {err.strip()}"
            if sock_path.exists():
                break
            time.sleep(0.05)
        if not sock_path.exists():
            return False, "allowlist_proxy socket did not appear"

        bridge_probe = (
            "import json, os, socket, sys\n"
            "from urllib.parse import urlparse\n"
            "echo_port = int(sys.argv[1])\n"
            "proxy_url = os.environ.get('HTTPS_PROXY', '')\n"
            "parsed = urlparse(proxy_url)\n"
            "assert parsed.hostname == '127.0.0.1' and parsed.port, f'Bad HTTPS_PROXY={proxy_url!r}'\n"
            "def _send_connect(req: bytes, marker: bytes) -> bytes:\n"
            "    with socket.create_connection((parsed.hostname, parsed.port), timeout=3.0) as c:\n"
            "        c.sendall(req)\n"
            "        buf = bytearray()\n"
            "        while marker not in buf:\n"
            "            chunk = c.recv(4096)\n"
            "            if not chunk:\n"
            "                break\n"
            "            buf.extend(chunk)\n"
            "        return bytes(buf)\n"
            "denied = _send_connect(b'CONNECT unauthorized.invalid:443 HTTP/1.1\\r\\nHost: unauthorized.invalid:443\\r\\n\\r\\n', b'403 Forbidden')\n"
            "assert b'403 Forbidden' in denied, f'Expected 403, got {denied!r}'\n"
            "allowed = _send_connect(\n"
            "    f'CONNECT 127.0.0.1:{echo_port} HTTP/1.1\\r\\nHost: 127.0.0.1:{echo_port}\\r\\n\\r\\n'.encode('ascii') + b'\\x16\\x03\\x01hello',\n"
            "    b'BRIDGE_ECHO:\\x16\\x03\\x01hello',\n"
            ")\n"
            "assert b'HTTP/1.1 200' in allowed and b'BRIDGE_ECHO:\\x16\\x03\\x01hello' in allowed, f'Bad allowed={allowed!r}'\n"
            "try:\n"
            "    s = socket.create_connection(('1.1.1.1', 53), timeout=1.0)\n"
            "    s.close()\n"
            "    direct_blocked = False\n"
            "except OSError:\n"
            "    direct_blocked = True\n"
            "print(json.dumps({'proxy_wired': True, 'direct_blocked': direct_blocked}))\n"
        )
        runtime_ro_args = build_ro_dir_args(collect_runtime_ro_dirs([sys.executable], ws))
        res = subprocess.run(
            [
                str(wrapper_path),
                "--workspace",
                str(ws),
                "--egress-sock",
                str(sock_path),
                *runtime_ro_args,
                "--",
                sys.executable,
                "-B",
                "-c",
                bridge_probe,
                str(echo_port),
            ],
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        if res.returncode != 0:
            return False, f"bridge probe rc={res.returncode} stderr={res.stderr.strip()[:240]}"
        info = json.loads(res.stdout.strip())
        if not info.get("proxy_wired") or not info.get("direct_blocked"):
            return False, f"Unexpected bridge info: {info}"
        return True, "HTTPS_PROXY loopback bridge wired inside --unshare-net (403 deny + pipelined echo pass)"
    finally:
        stop_echo.set()
        if proxy_proc.poll() is None:
            proxy_proc.terminate()
            try:
                proxy_proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proxy_proc.kill()
                proxy_proc.wait(timeout=2.0)
        if proxy_proc.stdout:
            proxy_proc.stdout.close()
        if proxy_proc.stderr:
            proxy_proc.stderr.close()
        echo_srv.close()
        echo_thread.join(timeout=2.0)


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
