#!/usr/bin/env python3
"""Model-free V2 canonical live-integration wiring, gate, proxy, timeout, and redaction tests."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

REPO_ROOT = Path(__file__).resolve().parent.parent
BENCHMARK_ROOT = REPO_ROOT / "benchmarks" / "virtuoso-vs-ordewell"
DRIVERS_DIR = BENCHMARK_ROOT / "drivers"
STARTER_DIR = BENCHMARK_ROOT / "starter" / "stock-reserve-service"
VERIFIER_DIR = BENCHMARK_ROOT / "verifier"

for p in (str(REPO_ROOT), str(DRIVERS_DIR), str(VERIFIER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import allowlist_proxy  # noqa: E402
import metrics_collector  # noqa: E402
import ordewell_driver  # noqa: E402
import preflight_security_check  # noqa: E402
import self_test_reference  # noqa: E402
import verify_benchmark  # noqa: E402
import virtuoso_driver  # noqa: E402


def _bwrap_supported() -> bool:
    if not shutil.which("bwrap"):
        return False
    probe = subprocess.run(
        ["bwrap", "--ro-bind", "/", "/", "--unshare-net", "--", sys.executable, "-B", "-c", "print('ok')"],
        capture_output=True,
        text=True,
        timeout=5.0,
    )
    return probe.returncode == 0 and "ok" in probe.stdout


def _start_egress_proxy(sock_path: Path):
    if sock_path.exists():
        sock_path.unlink()
    server = allowlist_proxy._UnixThreadingServer(
        str(sock_path),
        allowlist_proxy.AllowlistProxyHandler,
        allowlist_proxy.DEFAULT_ALLOWLIST,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _git(ws: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(ws),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_git_repo(ws: Path) -> str:
    _git(ws, "init", "-b", "main")
    _git(ws, "config", "user.name", "Benchmark Integration Test")
    _git(ws, "config", "user.email", "bench-test@example.invalid")
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "Starter baseline")
    return _git(ws, "rev-parse", "HEAD")


class _MockOrdewellDaemonHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        state = self.server.daemon_state  # type: ignore[attr-defined]
        parsed = urllib.parse.urlparse(self.path)
        parts = parsed.path.strip("/").split("/")
        state["requests"].append(("GET", parsed.path))
        if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
            sid = urllib.parse.unquote(parts[2])
            self._send_json(200, state["sessions"][sid])
            return
        if len(parts) == 5 and parts[:2] == ["api", "plans"] and parts[3:] == ["isolation", "diff"]:
            sid = urllib.parse.unquote(parts[2])
            self._send_json(200, state["diffs"][sid])
            return
        self._send_json(404, {"error": f"Unknown GET route: {self.path}"})

    def do_POST(self) -> None:  # noqa: N802
        state = self.server.daemon_state  # type: ignore[attr-defined]
        parsed = urllib.parse.urlparse(self.path)
        parts = parsed.path.strip("/").split("/")
        payload = self._read_json()
        state["requests"].append(("POST", parsed.path, payload))
        if len(parts) == 4 and parts[:2] == ["api", "plans"] and parts[3] == "generate":
            sid = urllib.parse.unquote(parts[2])
            state.setdefault("generated", []).append((sid, payload))
            for t in state["sessions"][sid].get("tasks", []):
                if t.get("stage") == payload.get("stage") and t.get("status") == "completed":
                    t["status"] = "queued"
            self._send_json(200, {"sessionId": sid, "status": "planned", "stage": payload.get("stage")})
            return
        if len(parts) == 4 and parts[:2] == ["api", "plans"] and parts[3] == "execute-command":
            sid = urllib.parse.unquote(parts[2])
            cmd = payload.get("command")
            state.setdefault("commands", []).append((sid, payload))
            if cmd == "run_task":
                for t in state["sessions"][sid].get("tasks", []):
                    if t.get("id") == payload.get("task"):
                        t["status"] = "completed"
            if state.get("simulate_autoprogress_after_run_task") and cmd == "run_task":
                # Simulate upstream TaskOrchestrator.tick() moving into task2 after task_complete.
                state["sessions"][sid]["active_stage"] = "task2"
                for t in state["sessions"][sid]["tasks"]:
                    if t["stage"] == "task1":
                        t["status"] = "completed"
                    elif t["stage"] == "task2":
                        t["status"] = "running"
            self._send_json(
                200,
                {
                    "sessionId": sid,
                    "command": cmd,
                    "changed_files": state["diffs"][sid].get("changed_files", []),
                },
            )
            return
        if len(parts) == 4 and parts[:2] == ["api", "plans"] and parts[3] == "stop":
            sid = urllib.parse.unquote(parts[2])
            state.setdefault("stops", []).append((sid, payload))
            state["sessions"][sid]["stopped"] = True
            self._send_json(200, {"sessionId": sid, "stopped": True})
            return
        if len(parts) == 5 and parts[:2] == ["api", "plans"] and parts[3:] == ["isolation", "merge"]:
            sid = urllib.parse.unquote(parts[2])
            state.setdefault("merges", []).append((sid, payload))
            self._send_json(200, {"sessionId": sid, "merged": True})
            return
        self._send_json(404, {"error": f"Unknown POST route: {self.path}"})


class BenchmarkV2LiveIntegrationTests(unittest.TestCase):
    def test_double_lock_requires_confirm_live_and_preflight(self) -> None:
        clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/tmp/empty-home-does-not-exist"}

        for driver_name in ("virtuoso_driver.py", "ordewell_driver.py"):
            res = subprocess.run(
                [sys.executable, "-B", str(DRIVERS_DIR / driver_name), "--run"],
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=15.0,
            )
            self.assertEqual(res.returncode, 1)
            data = json.loads(res.stdout)
            self.assertEqual(data["overall_status"], "BLOCKED_LIVE_CONFIRMATION_REQUIRED")
            self.assertEqual(data["model_calls"], 0)

        v_bad_timeout = subprocess.run(
            [
                sys.executable,
                "-B",
                str(DRIVERS_DIR / "virtuoso_driver.py"),
                "--run",
                "--confirm-live",
                "--timeout-seconds",
                "0",
            ],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        self.assertEqual(v_bad_timeout.returncode, 1)
        v_bad_data = json.loads(v_bad_timeout.stdout)
        self.assertEqual(v_bad_data["overall_status"], "BLOCKED")
        checks = {c["id"]: c for c in v_bad_data["preflight"]["checks"]}
        self.assertEqual(checks["runtime_timeout"]["status"], "BLOCKED")

        o_confirm = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "ordewell_driver.py"), "--run", "--confirm-live"],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        self.assertEqual(o_confirm.returncode, 1)
        o_data = json.loads(o_confirm.stdout)
        # The per-task review hook is never assumed: live run stays BLOCKED_UNSAFE_AUTOPROGRESSION.
        self.assertEqual(o_data["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION")
        o_checks = {c["id"]: c for c in o_data["preflight"]["checks"]}
        self.assertEqual(o_checks["ordewell_orchestrator_hook"]["status"], "BLOCKED")
        self.assertIn("BLOCKED_UNSAFE_AUTOPROGRESSION", o_checks["ordewell_orchestrator_hook"]["detail"])
        self.assertNotIn("ORDEWELL_GATE_VERIFIED", o_confirm.stdout)

    def test_virtuoso_canonical_orchestrator_3_stage_model_free_integration(self) -> None:
        if not _bwrap_supported():
            self.fail("BLOCKED: bwrap required for Virtuoso canonical live-integration test")

        with tempfile.TemporaryDirectory(prefix="virtuoso-live-wire-v2-") as tmp:
            root = Path(tmp).resolve()
            bin_dir = root / "mock-bin"
            bin_dir.mkdir()
            sock_path = root / "egress.sock"
            codex_auth = root / "codex_auth.json"
            claude_auth = root / "claude_auth.json"
            codex_auth.write_text('{"token":"mock-codex-auth"}\n', encoding="utf-8")
            claude_auth.write_text('{"claudeAiOauth":"mock-claude-auth"}\n', encoding="utf-8")

            ref_stage_dir = root / "ref-stage"
            ref_stage_dir.mkdir()
            (ref_stage_dir / "models.py").write_text(self_test_reference.REFERENCE_MODELS_PY, encoding="utf-8")
            (ref_stage_dir / "server.py").write_text(self_test_reference.REFERENCE_SERVER_PY, encoding="utf-8")
            (ref_stage_dir / "README.md").write_text(self_test_reference.REFERENCE_README_MD, encoding="utf-8")
            (ref_stage_dir / "test_starter.py").write_text(self_test_reference.REFERENCE_TESTS_PY, encoding="utf-8")
            (ref_stage_dir / "test_models.py").write_text(
                self_test_reference.REFERENCE_TEST_MODELS_PY, encoding="utf-8"
            )
            (ref_stage_dir / "test_http_api.py").write_text(
                self_test_reference.REFERENCE_TEST_HTTP_API_PY, encoding="utf-8"
            )
            (ref_stage_dir / "test_integration_e2e.py").write_text(
                self_test_reference.REFERENCE_TEST_INTEGRATION_E2E_PY, encoding="utf-8"
            )

            mock_codex = bin_dir / "mock_codex_v2"
            mock_codex.write_text(
                f"""#!{sys.executable} -B
import json, os, pathlib, shutil, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.147.0")
    raise SystemExit(0)
if args == ["--help"]:
    print("--sandbox read-only workspace-write --ask-for-approval never")
    raise SystemExit(0)
if args == ["exec", "--help"]:
    print("Run Codex non-interactively --cd --ephemeral --ignore-user-config --color")
    raise SystemExit(0)
if "--version" in args:
    print("codex-cli 0.147.0")
    raise SystemExit(0)

# Inside sandbox execution (model-free deterministic staging)
assert os.getcwd() == "/workspace", os.getcwd()
assert os.environ.get("HTTPS_PROXY", "").startswith("http://127.0.0.1:")
assert "OPENAI_API_KEY" not in os.environ
assert pathlib.Path.home().joinpath(".codex/auth.json").is_file()
assert not pathlib.Path.home().joinpath(".claude/.credentials.json").exists()
assert not pathlib.Path.home().joinpath(".ssh").exists()

ws = pathlib.Path("/workspace")
ref = pathlib.Path("{ref_stage_dir}")
models_txt = (ws / "stock_reserve" / "models.py").read_text(encoding="utf-8")
if "NotImplementedError" in models_txt:
    shutil.copy2(ref / "models.py", ws / "stock_reserve" / "models.py")
    shutil.copy2(ref / "test_starter.py", ws / "tests" / "test_starter.py")
    shutil.copy2(ref / "test_models.py", ws / "tests" / "test_models.py")
    stage_done = "task1"
else:
    shutil.copy2(ref / "README.md", ws / "README.md")
    shutil.copy2(ref / "test_integration_e2e.py", ws / "tests" / "test_integration_e2e.py")
    stage_done = "task3"
print(json.dumps({{"mock_codex_stage": stage_done}}))
""",
                encoding="utf-8",
            )
            mock_codex.chmod(0o755)

            mock_claude = bin_dir / "mock_claude_v2"
            mock_claude.write_text(
                f"""#!{sys.executable} -B
import json, os, pathlib, shutil, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.0 (Claude Code)")
    raise SystemExit(0)

assert os.getcwd() == "/workspace", os.getcwd()
assert os.environ.get("HTTPS_PROXY", "").startswith("http://127.0.0.1:")
assert "ANTHROPIC_API_KEY" not in os.environ
assert pathlib.Path.home().joinpath(".claude.json").is_file()
assert not pathlib.Path.home().joinpath(".codex/auth.json").exists()
assert not pathlib.Path.home().joinpath(".ssh").exists()

ws = pathlib.Path("/workspace")
ref = pathlib.Path("{ref_stage_dir}")
assert "class InsufficientStockError" in (ws / "stock_reserve" / "models.py").read_text(encoding="utf-8")
shutil.copy2(ref / "server.py", ws / "stock_reserve" / "server.py")
shutil.copy2(ref / "test_http_api.py", ws / "tests" / "test_http_api.py")
print(json.dumps({{"mock_claude_stage": "task2"}}))
""",
                encoding="utf-8",
            )
            mock_claude.chmod(0o755)

            server, _thread = _start_egress_proxy(sock_path)
            metrics_path = root / "v2_metrics.jsonl"
            try:
                orch = virtuoso_driver.VirtuosoCanonicalOrchestrator(
                    state_dir=root / "virtuoso-state",
                    codex_bin=str(mock_codex),
                    claude_bin=str(mock_claude),
                    egress_sock=sock_path,
                    codex_auth_file=codex_auth,
                    claude_auth_file=claude_auth,
                    ro_dirs=[bin_dir, ref_stage_dir],
                    timeout_seconds=30.0,
                    require_egress=True,
                    require_auth=True,
                    execution_mode="mock_integration",
                )

                # Negative: cannot start Task 2 before Task 1 ACCEPTED
                blocked_t2 = orch.run_stage("task2")
                self.assertEqual(blocked_t2["overall_status"], "BLOCKED_REVIEW_NOT_ACCEPTED")

                # Stage 1: CodexAdapter inside bwrap
                r1 = orch.run_stage("task1", metrics_out=metrics_path, run_id="v2-wire-test")
                self.assertEqual(r1["overall_status"], "STAGE_REVIEW_PENDING", r1)
                self.assertEqual(r1["model_calls"], 0)
                self.assertEqual(r1["canonical_records"]["agent"], "codex")
                self.assertEqual(r1["canonical_records"]["review_status"], "pending")
                self.assertIsNone(r1["canonical_records"]["review_decision"])
                self.assertEqual(r1["canonical_records"]["downstream_states"]["task2"], "blocked")
                self.assertEqual(r1["canonical_records"]["downstream_states"]["task3"], "blocked")
                self.assertTrue(r1["safety_invariants"]["no_auto_accept"])
                self.assertTrue(r1["safety_invariants"]["no_publish"])

                ws1 = Path(r1["canonical_records"]["workspace_path"])
                v1 = verify_benchmark.verify_workspace(ws1, "task1")
                self.assertEqual(v1["exit_code"], 0, v1)
                self.assertEqual(v1["summary"]["passed"], 11)

                # Negative: Task 2 still blocked while Task 1 review is PENDING
                still_blocked_t2 = orch.run_stage("task2")
                self.assertEqual(still_blocked_t2["overall_status"], "BLOCKED_REVIEW_NOT_ACCEPTED")

                # Test-operator accepts Task 1 -> Task 2 runs from Task 1 snapshot_commit
                acc1 = orch.accept_review_for_stage("task1")
                t1_commit = acc1["snapshot_commit"]
                self.assertTrue(t1_commit)

                r2 = orch.run_stage("task2", metrics_out=metrics_path, run_id="v2-wire-test")
                self.assertEqual(r2["overall_status"], "STAGE_REVIEW_PENDING", r2)
                self.assertEqual(r2["canonical_records"]["agent"], "claude-code")
                self.assertEqual(r2["canonical_records"]["parent_accepted_commit"], t1_commit)
                self.assertIn(t1_commit, r2["canonical_records"]["dependency_snapshots"])
                self.assertTrue(r2["canonical_records"]["composed_base_commit"])
                self.assertEqual(r2["canonical_records"]["review_status"], "pending")

                ws2 = Path(r2["canonical_records"]["workspace_path"])
                v2 = verify_benchmark.verify_workspace(ws2, "task2")
                self.assertEqual(v2["exit_code"], 0, v2)
                self.assertEqual(v2["summary"]["passed"], 21)

                # Negative: Task 3 blocked before Task 2 ACCEPTED
                blocked_t3 = orch.run_stage("task3")
                self.assertEqual(blocked_t3["overall_status"], "BLOCKED_REVIEW_NOT_ACCEPTED")

                acc2 = orch.accept_review_for_stage("task2")
                t2_commit = acc2["snapshot_commit"]

                r3 = orch.run_stage("task3", metrics_out=metrics_path, run_id="v2-wire-test")
                self.assertEqual(r3["overall_status"], "STAGE_REVIEW_PENDING", r3)
                self.assertEqual(r3["canonical_records"]["agent"], "codex")
                self.assertEqual(r3["canonical_records"]["parent_accepted_commit"], t2_commit)
                self.assertIn(t2_commit, r3["canonical_records"]["dependency_snapshots"])
                self.assertTrue(r3["canonical_records"]["composed_base_commit"])
                self.assertEqual(r3["canonical_records"]["review_status"], "pending")

                ws3 = Path(r3["canonical_records"]["workspace_path"])
                self.assertTrue((ws3 / ".git").exists(), "Virtuoso worktree .git metadata missing")
                snap3 = r3["canonical_records"]["snapshot_commit"]
                verify_clone = root / "verify-snap3"
                subprocess.run(
                    ["git", "clone", str(orch.projects_root / orch.PROJECT_NAME), str(verify_clone)],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                subprocess.run(
                    ["git", "-C", str(verify_clone), "checkout", "-B", "candidate", snap3],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                v_all = verify_benchmark.verify_workspace(verify_clone, "all")
                self.assertEqual(v_all["exit_code"], 0, v_all)
                self.assertEqual(v_all["summary"]["passed"], 26)

                # PlanPublishService preflight after test-only task3 accept (NEVER calls publish_plan)
                orch.accept_review_for_stage("task3")
                pub_pre = orch.prepare_publish_preflight()
                self.assertFalse(pub_pre["published"])
                self.assertEqual(pub_pre["integration_status"], "ready")

                lines = metrics_path.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(lines), 3)
                records = [json.loads(line) for line in lines]
                self.assertEqual([rec["task_key"] for rec in records], ["domain_concurrency", "http_api", "integration_readme"])
                for rec in records:
                    self.assertEqual(rec["execution_mode"], "mock_integration")
                    self.assertEqual(rec["model_calls"], 0)
                    self.assertFalse(rec["publish_authorized"])
                    self.assertEqual(rec["review_status"], "pending")
                    self.assertIsNotNone(rec["stage_transitions"])
                self.assertEqual(records[1]["parent_accepted_commit"], t1_commit)
                self.assertEqual(records[2]["parent_accepted_commit"], t2_commit)
            finally:
                server.shutdown()
                server.server_close()

    def test_ordewell_mock_daemon_autoprogress_stop_and_gated_3_stage_flow(self) -> None:
        if not _bwrap_supported():
            self.fail("BLOCKED: bwrap required for Ordewell mock daemon integration test")

        with tempfile.TemporaryDirectory(prefix="ordewell-daemon-wire-v2-") as tmp:
            root = Path(tmp).resolve()
            ws = root / "workspace"
            shutil.copytree(STARTER_DIR, ws, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            base_commit = _init_git_repo(ws)

            sock_path = root / "egress.sock"
            proxy_srv, _proxy_thr = _start_egress_proxy(sock_path)
            codex_auth = root / "codex_auth.json"
            codex_auth.write_text('{"token":"mock-ordewell-auth"}\n', encoding="utf-8")

            ref_stage_dir = root / "ref-stage"
            ref_stage_dir.mkdir()
            (ref_stage_dir / "models.py").write_text(self_test_reference.REFERENCE_MODELS_PY, encoding="utf-8")
            (ref_stage_dir / "server.py").write_text(self_test_reference.REFERENCE_SERVER_PY, encoding="utf-8")
            (ref_stage_dir / "README.md").write_text(self_test_reference.REFERENCE_README_MD, encoding="utf-8")
            (ref_stage_dir / "test_starter.py").write_text(self_test_reference.REFERENCE_TESTS_PY, encoding="utf-8")
            (ref_stage_dir / "test_models.py").write_text(
                self_test_reference.REFERENCE_TEST_MODELS_PY, encoding="utf-8"
            )
            (ref_stage_dir / "test_http_api.py").write_text(
                self_test_reference.REFERENCE_TEST_HTTP_API_PY, encoding="utf-8"
            )
            (ref_stage_dir / "test_integration_e2e.py").write_text(
                self_test_reference.REFERENCE_TEST_INTEGRATION_E2E_PY, encoding="utf-8"
            )

            daemon_state = {
                "requests": [],
                "stops": [],
                "merges": [],
                "simulate_autoprogress_after_run_task": True,
                "sessions": {
                    "sess-neg-1": {
                        "active_stage": "task1",
                        "tasks": [
                            {"id": "task1", "stage": "task1", "status": "queued"},
                            {"id": "task2", "stage": "task2", "status": "held"},
                            {"id": "task3", "stage": "task3", "status": "held"},
                        ],
                    },
                    "sess-unheld": {
                        "active_stage": "task1",
                        "tasks": [
                            {"id": "task1", "stage": "task1", "status": "queued"},
                            {"id": "task2", "stage": "task2", "status": "ready"},
                        ],
                    },
                    "sess-scope": {
                        "active_stage": "task1",
                        "tasks": [
                            {"id": "task1", "stage": "task1", "status": "queued"},
                            {"id": "task2", "stage": "task2", "status": "held"},
                        ],
                    },
                    "sess-clean": {
                        "active_stage": "task1",
                        "tasks": [
                            {"id": "task1", "stage": "task1", "status": "queued"},
                            {"id": "task2", "stage": "task2", "status": "held"},
                            {"id": "task3", "stage": "task3", "status": "held"},
                        ],
                    },
                },
                "diffs": {
                    "sess-neg-1": {"changed_files": ["stock_reserve/models.py"]},
                    "sess-unheld": {"changed_files": ["stock_reserve/models.py"]},
                    "sess-scope": {"changed_files": ["stock_reserve/models.py", "stock_reserve/server.py"]},
                    "sess-clean": {
                        "changed_files": [
                            "stock_reserve/models.py",
                            "tests/test_models.py",
                            "tests/test_starter.py",
                        ]
                    },
                },
            }

            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockOrdewellDaemonHandler)
            httpd.daemon_state = daemon_state  # type: ignore[attr-defined]
            port = httpd.server_address[1]
            http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            http_thread.start()
            daemon_url = f"http://127.0.0.1:{port}"
            metrics_path = root / "ordewell_metrics.jsonl"

            try:
                guard = ordewell_driver.StageGateGuard(root / "stage_gate.json")
                guard.authorize_stage(stage="task1", operator_token="tok-1", base_commit=base_commit)

                # Negative A: multi-task run_plan refused on OrdewellDaemonClient
                client = ordewell_driver.OrdewellDaemonClient(daemon_url)
                with self.assertRaises(PermissionError):
                    client.execute_command("sess-clean", command="run_plan", workspace=str(ws))

                # Negative B: unheld Task 2 refused before run_task launch and triggers /stop
                b_unheld = ordewell_driver.OrdewellOrchestrationBoundary(
                    workspace=ws,
                    guard=guard,
                    daemon_url=daemon_url,
                    session_id="sess-unheld",
                    metrics_path=metrics_path,
                )
                res_unheld = b_unheld.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(res_unheld["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION")
                self.assertTrue(res_unheld["stop_issued"])

                # Negative C: TaskOrchestrator.tick() auto-advances after task_complete -> POST /stop issued
                b_autoadv = ordewell_driver.OrdewellOrchestrationBoundary(
                    workspace=ws,
                    guard=guard,
                    daemon_url=daemon_url,
                    session_id="sess-neg-1",
                    metrics_path=metrics_path,
                )
                res_autoadv = b_autoadv.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(res_autoadv["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION")
                self.assertTrue(res_autoadv["stop_issued"])
                self.assertTrue(any(sid == "sess-neg-1" for sid, _ in daemon_state["stops"]))

                # A dispatched-then-blocked stage consumed its one-shot authorization: it stays closed
                # until the operator re-authorizes with a fresh token (token replay is refused).
                self.assertEqual(
                    b_autoadv.execute_bounded_stage("task1", goal="Stage 1")["overall_status"], "BLOCKED"
                )
                with self.assertRaises(ordewell_driver.StageGateError):
                    guard.authorize_stage(stage="task1", operator_token="tok-1", base_commit=base_commit)
                guard.authorize_stage(stage="task1", operator_token="tok-1b", base_commit=base_commit)

                # Negative D: out-of-scope file change during task1 blocked and stopped
                daemon_state["simulate_autoprogress_after_run_task"] = False
                b_scope = ordewell_driver.OrdewellOrchestrationBoundary(
                    workspace=ws,
                    guard=guard,
                    daemon_url=daemon_url,
                    session_id="sess-scope",
                    metrics_path=metrics_path,
                )
                res_scope = b_scope.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(res_scope["overall_status"], "BLOCKED")
                self.assertTrue(res_scope["stop_issued"])
                self.assertEqual(res_scope["violations"], ["stock_reserve/server.py"])
                guard.authorize_stage(stage="task1", operator_token="tok-1c", base_commit=base_commit)

                # Positive 3-stage gated flow inside bwrap + egress proxy -> passes 26/26 without merge_run
                b_clean = ordewell_driver.OrdewellOrchestrationBoundary(
                    workspace=ws,
                    guard=guard,
                    daemon_url=daemon_url,
                    session_id="sess-clean",
                    egress_sock=sock_path,
                    codex_auth_file=codex_auth,
                    metrics_path=root / "ordewell_clean_metrics.jsonl",
                )

                res_s1 = b_clean.execute_bounded_stage(
                    "task1",
                    goal="Stage 1 domain",
                    parent_accepted_commit=None,
                    sandbox_worker_cmd=[
                        sys.executable,
                        "-B",
                        "-c",
                        (
                            "import shutil; "
                            f"shutil.copy2('{ref_stage_dir}/models.py', '/workspace/stock_reserve/models.py'); "
                            f"shutil.copy2('{ref_stage_dir}/test_starter.py', '/workspace/tests/test_starter.py'); "
                            f"shutil.copy2('{ref_stage_dir}/test_models.py', '/workspace/tests/test_models.py')"
                        ),
                    ],
                    extra_ro_dirs=[ref_stage_dir],
                )
                self.assertEqual(res_s1["overall_status"], "PASS_PENDING_REVIEW", res_s1)
                self.assertFalse(res_s1["auto_merged"])
                self.assertEqual(verify_benchmark.verify_workspace(ws, "task1")["summary"]["passed"], 11)
                _git(ws, "add", ".")
                _git(ws, "commit", "-m", "Accept stage 1")
                c1 = _git(ws, "rev-parse", "HEAD")

                # Gate still blocks task2 until the operator ACCEPTs task1 and authorizes task2 from c1
                self.assertEqual(b_clean.execute_bounded_stage("task2", goal="Stage 2")["overall_status"], "BLOCKED")
                with self.assertRaises(ordewell_driver.StageGateError):
                    guard.authorize_stage(stage="task2", operator_token="tok-2-early", base_commit=c1)
                guard.accept_review(stage="task1", operator_token="acc-1", accepted_commit=c1)
                with self.assertRaises(ordewell_driver.StageGateError):
                    guard.authorize_stage(stage="task2", operator_token="tok-2-wrong", base_commit=base_commit)
                guard.authorize_stage(stage="task2", operator_token="tok-2", base_commit=c1)
                daemon_state["sessions"]["sess-clean"]["active_stage"] = "task2"
                daemon_state["diffs"]["sess-clean"] = {
                    "changed_files": ["stock_reserve/server.py", "tests/test_http_api.py"]
                }

                res_s2 = b_clean.execute_bounded_stage(
                    "task2",
                    goal="Stage 2 HTTP",
                    parent_accepted_commit=c1,
                    sandbox_worker_cmd=[
                        sys.executable,
                        "-B",
                        "-c",
                        (
                            "import shutil; "
                            f"shutil.copy2('{ref_stage_dir}/server.py', '/workspace/stock_reserve/server.py'); "
                            f"shutil.copy2('{ref_stage_dir}/test_http_api.py', '/workspace/tests/test_http_api.py')"
                        ),
                    ],
                    extra_ro_dirs=[ref_stage_dir],
                )
                self.assertEqual(res_s2["overall_status"], "PASS_PENDING_REVIEW", res_s2)
                self.assertEqual(verify_benchmark.verify_workspace(ws, "task2")["summary"]["passed"], 21)
                _git(ws, "add", ".")
                _git(ws, "commit", "-m", "Accept stage 2")
                c2 = _git(ws, "rev-parse", "HEAD")

                guard.accept_review(stage="task2", operator_token="acc-2", accepted_commit=c2)
                guard.authorize_stage(stage="task3", operator_token="tok-3", base_commit=c2)
                daemon_state["sessions"]["sess-clean"]["active_stage"] = "task3"
                daemon_state["diffs"]["sess-clean"] = {
                    "changed_files": ["README.md", "tests/test_integration_e2e.py"]
                }
                res_s3 = b_clean.execute_bounded_stage(
                    "task3",
                    goal="Stage 3 integration",
                    parent_accepted_commit=c2,
                    sandbox_worker_cmd=[
                        sys.executable,
                        "-B",
                        "-c",
                        (
                            "import shutil; "
                            f"shutil.copy2('{ref_stage_dir}/README.md', '/workspace/README.md'); "
                            f"shutil.copy2('{ref_stage_dir}/test_integration_e2e.py', '/workspace/tests/test_integration_e2e.py')"
                        ),
                    ],
                    extra_ro_dirs=[ref_stage_dir],
                )
                self.assertEqual(res_s3["overall_status"], "PASS_PENDING_REVIEW", res_s3)
                _git(ws, "add", ".")
                _git(ws, "commit", "-m", "Stage 3 candidate commit")
                self.assertEqual(verify_benchmark.verify_workspace(ws, "all")["summary"]["passed"], 26)
                self.assertEqual(daemon_state["merges"], [])

                clean_lines = [
                    json.loads(line)
                    for line in (root / "ordewell_clean_metrics.jsonl").read_text(encoding="utf-8").splitlines()
                ]
                pending_lines = [r for r in clean_lines if r["review_status"] == "pending"]
                blocked_lines = [r for r in clean_lines if r["review_status"] == "blocked"]
                self.assertEqual(len(pending_lines), 3)
                self.assertEqual(len(blocked_lines), 1)
                self.assertEqual(blocked_lines[0]["task_key"], "task2")
                self.assertEqual([r["task_key"] for r in pending_lines], ["task1", "task2", "task3"])
                self.assertEqual(pending_lines[1]["parent_accepted_commit"], c1)
                self.assertEqual(pending_lines[2]["parent_accepted_commit"], c2)
                self.assertTrue(all(r["sandbox_verified"] is True for r in pending_lines))
                self.assertFalse(blocked_lines[0]["sandbox_verified"])
                self.assertTrue(all(r["execution_mode"] == "mock_integration" and r["model_calls"] == 0 for r in clean_lines))
            finally:
                httpd.shutdown()
                httpd.server_close()
                proxy_srv.shutdown()
                proxy_srv.server_close()

    def test_secret_redaction_and_timeout_process_group_cleanup(self) -> None:
        raw_payload = {
            "openai": "sk-proj-secret1234567890abcdef",
            "anthropic": "sk-ant-secret1234567890abcdef",
            "gh": "ghp_1234567890abcdefghijklmnop",
            "auth": "Bearer verysecretbearertoken12345",
            "pem": "-----BEGIN PRIVATE KEY-----\nABC\n-----END PRIVATE KEY-----",
            "home_path": "/home/privateuser/virtuoso/secrets.json",
        }
        redacted = metrics_collector.redact_payload(raw_payload)
        serialized = json.dumps(redacted)
        for leaked in ("secret1234567890", "ghp_1234", "verysecretbearertoken", "-----BEGIN PRIVATE KEY", "privateuser"):
            self.assertNotIn(leaked, serialized)
        self.assertIn("/home/[REDACTED_USER]/virtuoso/secrets.json", serialized)

        if not _bwrap_supported():
            self.fail("BLOCKED: bwrap required for timeout process-group cleanup test")

        with tempfile.TemporaryDirectory(prefix="v2-timeout-pg-") as tmp:
            import fcntl

            root = Path(tmp).resolve()
            ws = root / "ws"
            ws.mkdir()
            lock_file = ws / "grandchild.lock"
            ready_file = ws / "grandchild.ready"
            runtime_ro_args = preflight_security_check.build_ro_dir_args(
                preflight_security_check.collect_runtime_ro_dirs([sys.executable], ws)
            )
            cmd = [
                str(DRIVERS_DIR / "bwrap_wrapper.sh"),
                "--workspace",
                str(ws),
                *runtime_ro_args,
                "--",
                sys.executable,
                "-B",
                "-c",
                (
                    "import pathlib, subprocess, sys, time; "
                    "p = subprocess.Popen([sys.executable, '-B', '-c', "
                    "\"import fcntl, pathlib, time; "
                    "f = open('/workspace/grandchild.lock', 'w'); "
                    "fcntl.flock(f, fcntl.LOCK_EX); "
                    "pathlib.Path('/workspace/grandchild.ready').write_text('locked'); "
                    "time.sleep(30)\"]); "
                    "time.sleep(30)"
                ),
            ]
            t0 = time.monotonic()
            rc, _out, _err, timed_out = ordewell_driver._run_sandboxed_process(cmd, timeout_seconds=0.6)
            elapsed = time.monotonic() - t0
            self.assertTrue(timed_out)
            self.assertEqual(rc, -1)
            self.assertLess(elapsed, 5.0)
            self.assertTrue(ready_file.is_file(), "Grandchild never started before timeout")
            with open(lock_file, "r+", encoding="utf-8") as fh:
                # Non-blocking flock MUST succeed immediately if grandchild was killed on timeout.
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh, fcntl.LOCK_UN)

    def test_ordewell_boundary_negative_errors_and_crosschecks(self) -> None:
        """MEDIUM-1 regression: connection refused, 5xx, timeout, missing tasks, unknown ID, diff mismatch, stop failure."""
        with tempfile.TemporaryDirectory(prefix="ordewell-neg-errors-") as tmp:
            root = Path(tmp).resolve()
            ws = root / "ws"
            shutil.copytree(STARTER_DIR, ws, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            base_commit = _init_git_repo(ws)

            guard = ordewell_driver.StageGateGuard(root / "gate.json")
            guard.authorize_stage(stage="task1", operator_token="tok-neg", base_commit=base_commit)
            metrics_path = root / "neg_metrics.jsonl"

            # 1. Connection refused -> structured BLOCKED (never unhandled ConnectionRefusedError)
            probe_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe_sock.bind(("127.0.0.1", 0))
            closed_port = probe_sock.getsockname()[1]
            probe_sock.close()

            b_refused = ordewell_driver.OrdewellOrchestrationBoundary(
                workspace=ws,
                guard=guard,
                daemon_url=f"http://127.0.0.1:{closed_port}",
                session_id="sess-refused",
                metrics_path=metrics_path,
            )
            r_refused = b_refused.execute_bounded_stage("task1", goal="Stage 1")
            self.assertEqual(r_refused["overall_status"], "BLOCKED")
            self.assertEqual(r_refused["exit_code"], 1)
            self.assertFalse(r_refused["stop_issued"])

            # Mock daemon with configurable fault injection
            fault_state = {
                "mode": "ok",
                "requests": [],
                "stops": [],
                "sessions": {
                    "sess-missing-tasks": {"active_stage": "task1"},
                    "sess-empty-tasks": {"active_stage": "task1", "tasks": []},
                    "sess-unknown-id": {
                        "active_stage": "task1",
                        "tasks": [
                            {"id": "task_plan_9f8e7d6c5b4a", "status": "queued"},
                            {"id": "uuid-2222-3333", "status": "running"},
                        ],
                    },
                    "sess-ok": {
                        "active_stage": "task1",
                        "tasks": [
                            {"id": "task1", "stage": "task1", "status": "queued"},
                            {"id": "task2", "stage": "task2", "status": "held"},
                        ],
                    },
                    "sess-autoprog": {
                        "active_stage": "task2",
                        "tasks": [
                            {"id": "task1", "stage": "task1", "status": "completed"},
                            {"id": "task2", "stage": "task2", "status": "running"},
                        ],
                    },
                },
                "diffs": {
                    "sess-ok": {"changed_files": ["stock_reserve/models.py"]},
                },
            }

            class _FaultyDaemonHandler(http.server.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format: str, *args: object) -> None:
                    return

                def _send_json(self, status: int, payload: dict) -> None:
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def _read_json(self) -> dict:
                    length = int(self.headers.get("Content-Length") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    return json.loads(raw.decode("utf-8"))

                def do_GET(self) -> None:  # noqa: N802
                    parsed = urllib.parse.urlparse(self.path)
                    parts = parsed.path.strip("/").split("/")
                    fault_state["requests"].append(("GET", parsed.path))
                    if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
                        sid = urllib.parse.unquote(parts[2])
                        if fault_state["mode"] == "timeout_post_dispatch" and any(
                            r[0] == "POST" and r[1].endswith("/execute-command") for r in fault_state["requests"]
                        ):
                            time.sleep(0.5)
                        self._send_json(200, fault_state["sessions"][sid])
                        return
                    if len(parts) == 5 and parts[:2] == ["api", "plans"] and parts[3:] == ["isolation", "diff"]:
                        sid = urllib.parse.unquote(parts[2])
                        if fault_state["mode"] == "500_on_diff":
                            self._send_json(500, {"error": "internal diff failure"})
                            return
                        self._send_json(200, fault_state["diffs"][sid])
                        return
                    self._send_json(404, {"error": "unknown"})

                def do_POST(self) -> None:  # noqa: N802
                    parsed = urllib.parse.urlparse(self.path)
                    parts = parsed.path.strip("/").split("/")
                    payload = self._read_json()
                    fault_state["requests"].append(("POST", parsed.path))
                    sid = urllib.parse.unquote(parts[2])
                    if parts[3] == "generate":
                        if fault_state["mode"] == "500_on_generate":
                            self._send_json(503, {"error": "daemon unavailable"})
                            return
                        for t in fault_state["sessions"][sid].get("tasks", []):
                            if t.get("stage") == payload.get("stage") and t.get("status") == "completed":
                                t["status"] = "queued"
                        self._send_json(200, {"sessionId": sid, "status": "planned"})
                        return
                    if parts[3] == "execute-command":
                        if fault_state["mode"] != "never_terminal":
                            for t in fault_state["sessions"][sid].get("tasks", []):
                                if t.get("id") == payload.get("task"):
                                    t["status"] = fault_state.get("terminal_status", "completed")
                        self._send_json(200, {"sessionId": sid, "command": payload.get("command")})
                        return
                    if parts[3] == "stop":
                        fault_state["stops"].append(sid)
                        if fault_state["mode"] == "stop_500":
                            self._send_json(500, {"error": "stop failed"})
                            return
                        self._send_json(200, {"sessionId": sid, "stopped": True})
                        return
                    self._send_json(404, {"error": "unknown"})

            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FaultyDaemonHandler)
            daemon_url = f"http://127.0.0.1:{httpd.server_address[1]}"
            thr = threading.Thread(target=httpd.serve_forever, daemon=True)
            thr.start()

            try:
                # 2a. 5xx on generate_plan -> structured BLOCKED without unhandled exception
                fault_state["mode"] = "500_on_generate"
                b_gen500 = ordewell_driver.OrdewellOrchestrationBoundary(
                    workspace=ws, guard=guard, daemon_url=daemon_url, session_id="sess-ok", metrics_path=metrics_path
                )
                r_gen500 = b_gen500.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(r_gen500["overall_status"], "BLOCKED")
                self.assertEqual(r_gen500["exit_code"], 1)
                self.assertFalse(r_gen500["stop_issued"])

                # 2b. 5xx on review_run_diff AFTER execute_command -> best-effort stop_execution + BLOCKED
                fault_state["mode"] = "500_on_diff"
                fault_state["stops"].clear()
                b_diff500 = ordewell_driver.OrdewellOrchestrationBoundary(
                    workspace=ws, guard=guard, daemon_url=daemon_url, session_id="sess-ok", metrics_path=metrics_path
                )
                r_diff500 = b_diff500.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(r_diff500["overall_status"], "BLOCKED")
                self.assertEqual(r_diff500["exit_code"], 1)
                self.assertTrue(r_diff500["stop_issued"])
                self.assertIn("sess-ok", fault_state["stops"])
                self.assertEqual(r_diff500["background_state"], "not_running:completed")

                # A post-dispatch failure consumed the authorization: re-entry is refused with zero dispatch
                # until the operator re-authorizes with a fresh (non-replayed) token.
                n_cmds = sum(1 for r in fault_state["requests"] if r[1].endswith("/execute-command"))
                r_consumed = b_diff500.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(r_consumed["overall_status"], "BLOCKED")
                self.assertFalse(r_consumed["command_dispatched"])
                self.assertEqual(
                    sum(1 for r in fault_state["requests"] if r[1].endswith("/execute-command")), n_cmds
                )
                with self.assertRaises(ordewell_driver.StageGateError):
                    guard.authorize_stage(stage="task1", operator_token="tok-neg", base_commit=base_commit)
                guard.authorize_stage(stage="task1", operator_token="tok-neg-2", base_commit=base_commit)

                # 3. Timeout after execute_command -> best-effort stop_execution + BLOCKED
                fault_state["mode"] = "timeout_post_dispatch"
                fault_state["requests"].clear()
                fault_state["stops"].clear()
                b_timeout = ordewell_driver.OrdewellOrchestrationBoundary(
                    workspace=ws,
                    guard=guard,
                    daemon_url=daemon_url,
                    session_id="sess-ok",
                    timeout_seconds=0.15,
                    metrics_path=metrics_path,
                )
                r_timeout = b_timeout.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(r_timeout["overall_status"], "BLOCKED")
                self.assertEqual(r_timeout["exit_code"], 1)
                self.assertTrue(r_timeout["stop_issued"])
                self.assertIn("sess-ok", fault_state["stops"])
                self.assertEqual(r_timeout["background_state"], "unknown_daemon_unreachable")
                guard.authorize_stage(stage="task1", operator_token="tok-neg-3", base_commit=base_commit)

                # 3b. HIGH-1: run_task acknowledged but the task never reaches a terminal state ->
                # bounded poll times out, stop attempted, liveness reported, never PASS_PENDING_REVIEW.
                fault_state["mode"] = "never_terminal"
                fault_state["stops"].clear()
                b_never = ordewell_driver.OrdewellOrchestrationBoundary(
                    workspace=ws,
                    guard=guard,
                    daemon_url=daemon_url,
                    session_id="sess-ok",
                    timeout_seconds=0.6,
                    liveness_probe_seconds=0.4,
                    poll_interval_seconds=0.05,
                    metrics_path=metrics_path,
                )
                r_never = b_never.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(r_never["overall_status"], "BLOCKED")
                self.assertTrue(r_never["timed_out"])
                self.assertTrue(r_never["stop_issued"])
                self.assertEqual(r_never["background_state"], "still_running:queued")
                guard.authorize_stage(stage="task1", operator_token="tok-neg-4", base_commit=base_commit)

                # 3c. HIGH-1: failed / cancelled / unknown terminal states fail closed.
                for bad_status in ("failed", "cancelled", "skipped", "mystery_state"):
                    fault_state["mode"] = "ok"
                    fault_state["terminal_status"] = bad_status
                    fault_state["stops"].clear()
                    b_bad = ordewell_driver.OrdewellOrchestrationBoundary(
                        workspace=ws, guard=guard, daemon_url=daemon_url, session_id="sess-ok",
                        metrics_path=metrics_path,
                    )
                    r_bad = b_bad.execute_bounded_stage("task1", goal="Stage 1")
                    self.assertEqual(r_bad["overall_status"], "BLOCKED", r_bad)
                    self.assertEqual(r_bad["task_status"], bad_status)
                    self.assertIn("fail-closed", r_bad["reason"])
                    ok_after, _ = guard.verify_can_enter_stage("task1")
                    self.assertFalse(ok_after)
                    for t in fault_state["sessions"]["sess-ok"]["tasks"]:
                        if t["id"] == "task1":
                            t["status"] = "queued"
                    guard.authorize_stage(
                        stage="task1", operator_token=f"tok-neg-bad-{bad_status}", base_commit=base_commit
                    )
                fault_state["terminal_status"] = "completed"

                # 4. Missing or empty tasks list -> fail-closed BLOCKED + stop
                fault_state["mode"] = "ok"
                for sid in ("sess-missing-tasks", "sess-empty-tasks"):
                    fault_state["stops"].clear()
                    b_miss = ordewell_driver.OrdewellOrchestrationBoundary(
                        workspace=ws, guard=guard, daemon_url=daemon_url, session_id=sid, metrics_path=metrics_path
                    )
                    r_miss = b_miss.execute_bounded_stage("task1", goal="Stage 1")
                    self.assertEqual(r_miss["overall_status"], "BLOCKED")
                    self.assertEqual(r_miss["exit_code"], 1)
                    self.assertTrue(r_miss["stop_issued"])
                    self.assertIn("missing_tasks_list", r_miss["reason"])

                # 5. Unknown UUID/hash task IDs without 'stage' -> fail-closed BLOCKED + stop
                fault_state["stops"].clear()
                b_unk = ordewell_driver.OrdewellOrchestrationBoundary(
                    workspace=ws,
                    guard=guard,
                    daemon_url=daemon_url,
                    session_id="sess-unknown-id",
                    metrics_path=metrics_path,
                )
                r_unk = b_unk.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(r_unk["overall_status"], "BLOCKED")
                self.assertEqual(r_unk["exit_code"], 1)
                self.assertTrue(r_unk["stop_issued"])
                self.assertIn("unknown_task_id", r_unk["reason"])

                # 6a. Changed-files mismatch: disk modified models.py + test_models.py, daemon reported only models.py
                (ws / "stock_reserve" / "models.py").write_text("# modified models\n", encoding="utf-8")
                (ws / "tests" / "test_models.py").write_text("# new test\n", encoding="utf-8")
                fault_state["stops"].clear()
                b_mismatch = ordewell_driver.OrdewellOrchestrationBoundary(
                    workspace=ws, guard=guard, daemon_url=daemon_url, session_id="sess-ok", metrics_path=metrics_path
                )
                r_mismatch = b_mismatch.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(r_mismatch["overall_status"], "BLOCKED")
                self.assertEqual(r_mismatch["exit_code"], 1)
                self.assertTrue(r_mismatch["stop_issued"])
                self.assertEqual(r_mismatch["mismatch"]["disk_only"], ["tests/test_models.py"])
                guard.authorize_stage(stage="task1", operator_token="tok-neg-5", base_commit=base_commit)

                # 6b. Disk out-of-scope edit hidden by daemon diff -> caught by real git status cross-check
                (ws / "tests" / "test_models.py").unlink()
                (ws / "stock_reserve" / "server.py").write_text("# out of scope edit\n", encoding="utf-8")
                r_hidden_scope = b_mismatch.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(r_hidden_scope["overall_status"], "BLOCKED")
                self.assertEqual(r_hidden_scope["exit_code"], 1)
                self.assertTrue(r_hidden_scope["stop_issued"])
                self.assertEqual(r_hidden_scope["violations"], ["stock_reserve/server.py"])
                guard.authorize_stage(stage="task1", operator_token="tok-neg-6", base_commit=base_commit)

                # 7. stop_execution failure (HTTP 500 on /stop) -> structured non-zero error with stop_issued=False & stop_error
                fault_state["mode"] = "stop_500"
                b_stop_fail = ordewell_driver.OrdewellOrchestrationBoundary(
                    workspace=ws,
                    guard=guard,
                    daemon_url=daemon_url,
                    session_id="sess-autoprog",
                    metrics_path=metrics_path,
                )
                r_stop_fail = b_stop_fail.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(r_stop_fail["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION")
                self.assertEqual(r_stop_fail["exit_code"], 1)
                self.assertFalse(r_stop_fail["stop_issued"])
                self.assertIn("stop_error", r_stop_fail)

                # Confirm error-path metrics were written with sandbox_verified=False and full schema fields
                schema = json.loads(
                    (BENCHMARK_ROOT / "results" / "v2-results-schema.json").read_text(encoding="utf-8")
                )
                req_fields = set(schema["required_run_fields"])
                records = [json.loads(line) for line in metrics_path.read_text(encoding="utf-8").splitlines()]
                self.assertGreaterEqual(len(records), 7)
                for rec in records:
                    self.assertTrue(req_fields.issubset(rec.keys()), f"Missing schema fields: {req_fields - rec.keys()}")
                    self.assertFalse(rec["sandbox_verified"])
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_sandbox_runtime_mounts_workdir_auth_and_metric_schema_alignment(self) -> None:
        """HIGH-1/MEDIUM-2/LOW-1 regressions: non-/usr Python/shebang prefix, dot-dot/symlink rejection, auth preflight alignment, schema."""
        if not _bwrap_supported():
            self.fail("BLOCKED: bwrap required for sandbox runtime & traversal regression tests")

        with tempfile.TemporaryDirectory(prefix="v2-sandbox-reg-") as tmp:
            root = Path(tmp).resolve()
            ws = root / "ws"
            ws.mkdir()

            # 1. Non-/usr Python runtime prefix (simulates /opt/hostedtoolcache or venv/pyenv/conda layout) + shebang script
            fake_prefix = root / "opt-python-prefix"
            (fake_prefix / "bin").mkdir(parents=True)
            (fake_prefix / "lib" / "python3.10").mkdir(parents=True)
            (fake_prefix / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            fake_py = fake_prefix / "bin" / "python3"
            fake_py.symlink_to(Path(sys.executable).resolve())

            script_dir = root / "cli-bin"
            script_dir.mkdir()
            shebang_cli = script_dir / "custom_tool"
            shebang_cli.write_text(
                f"#!{fake_py} -B\nimport os, sys\nprint('PREFIX_SHEBANG_OK:' + sys.executable)\n",
                encoding="utf-8",
            )
            shebang_cli.chmod(0o755)

            ro_dirs = preflight_security_check.collect_runtime_ro_dirs([str(shebang_cli)], ws)
            self.assertIn(fake_prefix, ro_dirs)
            self.assertIn(script_dir, ro_dirs)

            runner = virtuoso_driver.SandboxedProcessRunner(DRIVERS_DIR / "bwrap_wrapper.sh")
            res = runner.run([str(shebang_cli)], actor="codex", cwd=ws, timeout_seconds=10.0)
            self.assertTrue(res.success, res.stderr + res.stdout)
            self.assertIn("PREFIX_SHEBANG_OK:", res.stdout)
            self.assertTrue(runner.last_exec_sandbox_verified)

            # 2. --workdir dot-dot traversal and workspace symlink escape rejected fail-closed
            bad_wd = subprocess.run(
                [str(DRIVERS_DIR / "bwrap_wrapper.sh"), "--workspace", str(ws), "--workdir", "/workspace/../tmp", "--", "/bin/true"],
                capture_output=True,
                text=True,
                timeout=10.0,
            )
            self.assertNotEqual(bad_wd.returncode, 0)
            self.assertIn("BLOCKED", bad_wd.stderr)

            (ws / "link_out").symlink_to("/tmp")
            bad_wd_link = subprocess.run(
                [str(DRIVERS_DIR / "bwrap_wrapper.sh"), "--workspace", str(ws), "--workdir", "/workspace/link_out", "--", "/bin/true"],
                capture_output=True,
                text=True,
                timeout=10.0,
            )
            self.assertNotEqual(bad_wd_link.returncode, 0)
            self.assertIn("BLOCKED", bad_wd_link.stderr)
            (ws / "link_out").unlink()

            # 3. Forbidden --ro-dir mounts (/, /opt, $HOME, symlink to $HOME) fail closed
            home_sym = root / "sym_home"
            home_sym.symlink_to(Path.home())
            for bad_ro in ("/", "/opt", str(Path.home()), str(home_sym)):
                ro_res = subprocess.run(
                    [str(DRIVERS_DIR / "bwrap_wrapper.sh"), "--workspace", str(ws), "--ro-dir", bad_ro, "--", "/bin/true"],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                )
                self.assertNotEqual(ro_res.returncode, 0, f"Expected BLOCKED for --ro-dir {bad_ro}")
                self.assertIn("BLOCKED", ro_res.stderr)

            # 4. Symlink auth file and auth file inside workspace rejected fail-closed
            real_auth = root / "iso_auth.json"
            real_auth.write_text('{"token":"iso"}\n', encoding="utf-8")
            sym_auth = root / "sym_auth.json"
            sym_auth.symlink_to(real_auth)
            ws_auth = ws / "ws_auth.json"
            ws_auth.write_text('{"token":"bad"}\n', encoding="utf-8")

            for auth_flag in ("--auth-file", "--codex-auth-file", "--claude-auth-file"):
                for bad_auth in (sym_auth, ws_auth):
                    ares = subprocess.run(
                        [
                            str(DRIVERS_DIR / "bwrap_wrapper.sh"),
                            "--workspace",
                            str(ws),
                            auth_flag,
                            str(bad_auth),
                            "--",
                            "/bin/true",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=10.0,
                    )
                    self.assertNotEqual(ares.returncode, 0)
                    self.assertIn("BLOCKED", ares.stderr)

            # 5. run_preflight MUST NOT report READY with only OPENAI_API_KEY / ANTHROPIC_API_KEY
            old_env = dict(os.environ)
            try:
                for k in (
                    "VIRTUOSO_BENCHMARK_AUTH_FILE",
                    "VIRTUOSO_BENCHMARK_CLAUDE_AUTH_FILE",
                    "ORDEWELL_BENCHMARK_AUTH_FILE",
                    "ORDEWELL_BENCHMARK_CLAUDE_AUTH_FILE",
                ):
                    os.environ.pop(k, None)
                os.environ["OPENAI_API_KEY"] = "sk-test-env-only-should-block-1234567890"
                os.environ["ANTHROPIC_API_KEY"] = "sk-ant-env-only-should-block-1234567890"

                v_pre = virtuoso_driver.run_preflight(require_live_auth=True)
                v_checks = {c["id"]: c for c in v_pre["checks"]}
                self.assertEqual(v_pre["overall_status"], "BLOCKED")
                self.assertEqual(v_checks["auth_env"]["status"], "BLOCKED")
                self.assertEqual(v_checks["anthropic_auth_env"]["status"], "BLOCKED")

                o_pre = ordewell_driver.run_preflight(require_live_env=True)
                o_checks = {c["id"]: c for c in o_pre["checks"]}
                self.assertEqual(o_pre["overall_status"], "BLOCKED")
                self.assertEqual(o_checks["auth_env"]["status"], "BLOCKED")
                self.assertEqual(o_checks["claude_auth_env"]["status"], "BLOCKED")

                # Symlink auth file in VIRTUOSO_BENCHMARK_AUTH_FILE also blocked
                os.environ["VIRTUOSO_BENCHMARK_AUTH_FILE"] = str(sym_auth)
                os.environ["VIRTUOSO_BENCHMARK_CLAUDE_AUTH_FILE"] = str(sym_auth)
                v_sym = virtuoso_driver.run_preflight(require_live_auth=True)
                v_sym_checks = {c["id"]: c for c in v_sym["checks"]}
                self.assertEqual(v_sym_checks["auth_env"]["status"], "BLOCKED")
                self.assertEqual(v_sym_checks["anthropic_auth_env"]["status"], "BLOCKED")
            finally:
                os.environ.clear()
                os.environ.update(old_env)


if __name__ == "__main__":
    unittest.main()
