"""Negative, concurrency/race, real-contract, and readiness verification tests for Ordewell gate."""

from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse


REPO_ROOT = Path(__file__).resolve().parent.parent
BENCHMARK_ROOT = REPO_ROOT / "benchmarks" / "virtuoso-vs-ordewell"
STARTER_DIR = BENCHMARK_ROOT / "starter" / "stock-reserve-service"
DRIVERS_DIR = BENCHMARK_ROOT / "drivers"

if str(DRIVERS_DIR) not in sys.path:
    sys.path.insert(0, str(DRIVERS_DIR))

import ordewell_driver  # noqa: E402
import readiness_report  # noqa: E402


def _init_git_repo(ws: Path) -> str:
    subprocess.run(["git", "init", "-b", "master"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "bench@virtuoso.local"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Bench Test"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Starter baseline"], cwd=ws, check=True, capture_output=True)
    res = subprocess.run(["git", "-C", str(ws), "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return res.stdout.strip()


class _RealWireOrdewellDaemonHandler(http.server.BaseHTTPRequestHandler):
    """Mimics exact @ordewell/web@0.13.1 Bearer auth, Origin guard, session/load, and run_task shapes."""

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

    def _admit(self) -> bool:
        state = self.server.daemon_state  # type: ignore[attr-defined]
        if self.headers.get("Origin"):
            self._send_json(403, {"error": "Refused: Origin header forbidden"})
            return False
        token = state.get("bearer_token")
        if token and self.headers.get("Authorization") != f"Bearer {token}":
            self._send_json(401, {"error": "Unauthenticated: invalid bearer token"})
            return False
        return True

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        if not self._admit():
            return
        state = self.server.daemon_state  # type: ignore[attr-defined]
        parsed = urllib.parse.urlparse(self.path)
        parts = parsed.path.strip("/").split("/")
        if parsed.path == "/api/server":
            self._send_json(200, {"pid": os.getpid(), "port": 3742, "version": "0.13.1", "contract": 1, "live": False})
            return
        if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
            sid = urllib.parse.unquote(parts[2])
            self._send_json(200, state["sessions"][sid])
            return
        if len(parts) == 5 and parts[:2] == ["api", "plans"] and parts[3:] == ["isolation", "diff"]:
            sid = urllib.parse.unquote(parts[2])
            self._send_json(200, state["diffs"][sid])
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._admit():
            return
        state = self.server.daemon_state  # type: ignore[attr-defined]
        parsed = urllib.parse.urlparse(self.path)
        parts = parsed.path.strip("/").split("/")
        payload = self._read_json()

        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "load":
            sid = urllib.parse.unquote(parts[2])
            state.setdefault("loads", []).append(sid)
            sess = state["sessions"][sid]
            self._send_json(200, {"ok": True, "plan": sess["plan"], "run": sess.get("run")})
            return

        if len(parts) == 4 and parts[:2] == ["api", "plans"] and parts[3] == "execute-command":
            sid = urllib.parse.unquote(parts[2])
            cmd = payload.get("command")
            task_ref = payload.get("task")
            state.setdefault("commands", []).append((sid, payload))
            if cmd == "run_task" and not task_ref:
                self._send_json(400, {"error": 'run_task needs "task".', "code": "refused"})
                return
            if cmd == "run_task":
                with state["lock"]:
                    sess = state["sessions"][sid]
                    tasks = sess["run"]["tasks"]
                    target = next((t for t in tasks if t["id"] == task_ref), None)
                    if target is None:
                        self._send_json(400, {"error": f"Unknown task {task_ref}", "code": "refused"})
                        return
                    for dep_id in target.get("dependencies", []):
                        dep = next((t for t in tasks if t["id"] == dep_id), None)
                        if dep and dep.get("status") != "completed":
                            self._send_json(400, {"error": f"{task_ref} depends on {dep_id}", "code": "refused"})
                            return
                    target["status"] = "completed"
                    state["dispatched_tasks"].append(task_ref)
                    if state.get("inject_scheduled_after_task1") and task_ref == "task-1":
                        sess["run"]["activity"]["scheduled"] = True
            self._send_json(200, {"ok": True, "message": f"Started {task_ref}."})
            return

        if len(parts) == 4 and parts[:2] == ["api", "plans"] and parts[3] == "stop":
            sid = urllib.parse.unquote(parts[2])
            state.setdefault("stops", []).append(sid)
            self._send_json(200, {"status": "stopped"})
            return

        self._send_json(404, {"error": "not found"})


class OrdewellGateStressAndContractTests(unittest.TestCase):
    def test_real_wire_schema_bearer_auth_task_key_and_forbidden_commands(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-wire-contract-") as tmp:
            root = Path(tmp).resolve()
            ws = root / "ws"
            shutil.copytree(STARTER_DIR, ws, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            base = _init_git_repo(ws)

            daemon_state = {
                "lock": threading.Lock(),
                "bearer_token": "tok-secret-v0131",
                "loads": [],
                "commands": [],
                "dispatched_tasks": [],
                "stops": [],
                "inject_scheduled_after_task1": False,
                "sessions": {
                    "sess-wire": {
                        "meta": {"id": "sess-wire", "goal": "V2 wire", "status": "ready"},
                        "plan": {
                            "tasks": [
                                {"id": "task-1", "order": 1, "status": "pending", "dependencies": []},
                                {"id": "task-2", "order": 2, "status": "pending", "dependencies": ["task-1"]},
                                {"id": "task-3", "order": 3, "status": "pending", "dependencies": ["task-2"]},
                            ]
                        },
                        "run": {
                            "tasks": [
                                {"id": "task-1", "order": 1, "status": "pending", "dependencies": []},
                                {"id": "task-2", "order": 2, "status": "pending", "dependencies": ["task-1"]},
                                {"id": "task-3", "order": 3, "status": "pending", "dependencies": ["task-2"]},
                            ],
                            "activity": {
                                "starting": False,
                                "running": False,
                                "scheduled": False,
                                "resumable": False,
                                "advancesOnItsOwn": False,
                            },
                        },
                    }
                },
                "diffs": {"sess-wire": {"diff": "diff --git a/stock_reserve/models.py b/stock_reserve/models.py\n"}},
            }
            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RealWireOrdewellDaemonHandler)
            httpd.daemon_state = daemon_state  # type: ignore[attr-defined]
            thr = threading.Thread(target=httpd.serve_forever, daemon=True)
            thr.start()
            daemon_url = f"http://127.0.0.1:{httpd.server_address[1]}"
            try:
                # 1. Unauthenticated client rejected HTTP 401
                noauth = ordewell_driver.OrdewellDaemonClient(daemon_url)
                with self.assertRaisesRegex(RuntimeError, "HTTP 401"):
                    noauth.get_server()

                # 2. All auto-progression commands blocked fail-closed on client
                authed = ordewell_driver.OrdewellDaemonClient(daemon_url, bearer_token="tok-secret-v0131")
                for cmd in ("run_plan", "execute_plan", "approve_review", "force_start"):
                    with self.assertRaises(PermissionError):
                        authed.execute_command("sess-wire", command=cmd, workspace=str(ws), task_ref="task-2")

                # 3. Real session load + Stage 1 execute_bounded_stage dispatches {"command": "run_task", "task": "task-1"}
                (ws / "stock_reserve" / "models.py").write_text("# stage 1 edit\n", encoding="utf-8")
                guard = ordewell_driver.StageGateGuard(root / "gate.json")
                guard.authorize_stage(stage="task1", operator_token="op-1", base_commit=base)
                boundary = ordewell_driver.OrdewellOrchestrationBoundary(
                    workspace=ws,
                    guard=guard,
                    daemon_url=daemon_url,
                    session_id="sess-wire",
                    bearer_token="tok-secret-v0131",
                    skip_generate_when_loaded=True,
                )
                r1 = boundary.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(r1["overall_status"], "PASS_PENDING_REVIEW", r1)
                self.assertIn("sess-wire", daemon_state["loads"])
                self.assertEqual(daemon_state["dispatched_tasks"], ["task-1"])
                self.assertEqual(daemon_state["commands"][0][1], {"command": "run_task", "task": "task-1"})

                # 4. Negative: re-entering task1 OR entering task2 while task1 review pending MUST block & zero spawn!
                r1_dup = boundary.execute_bounded_stage("task1", goal="Stage 1")
                r2_early = boundary.execute_bounded_stage("task2", goal="Stage 2")
                self.assertEqual(r1_dup["overall_status"], "BLOCKED")
                self.assertEqual(r2_early["overall_status"], "BLOCKED")
                self.assertEqual(daemon_state["dispatched_tasks"], ["task-1"])

                # 5. Negative: scheduled=True on daemon triggers BLOCKED_UNSAFE_AUTOPROGRESSION + /stop
                daemon_state["sessions"]["sess-wire"]["run"]["activity"]["scheduled"] = True
                guard.authorize_stage(stage="task2", operator_token="op-2", base_commit=base)
                r2_sched = boundary.execute_bounded_stage("task2", goal="Stage 2")
                self.assertEqual(r2_sched["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION")
                self.assertTrue(r2_sched["stop_issued"])
                self.assertEqual(daemon_state["dispatched_tasks"], ["task-1"])
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_concurrency_race_stress_never_spawns_task2_while_task1_review_pending(self) -> None:
        """Spawn 12 barrier-synchronized threads racing task1/task2; at most 1 task1 runs, 0 task2 runs."""
        with tempfile.TemporaryDirectory(prefix="ow-race-stress-") as tmp:
            root = Path(tmp).resolve()
            ws = root / "ws"
            shutil.copytree(STARTER_DIR, ws, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            base = _init_git_repo(ws)
            (ws / "stock_reserve" / "models.py").write_text("# stage 1 edit\n", encoding="utf-8")

            daemon_state = {
                "lock": threading.Lock(),
                "bearer_token": "tok-race",
                "loads": [],
                "commands": [],
                "dispatched_tasks": [],
                "stops": [],
                "sessions": {
                    "sess-race": {
                        "meta": {"id": "sess-race", "goal": "Race test", "status": "ready"},
                        "plan": {
                            "tasks": [
                                {"id": "task-1", "order": 1, "status": "pending", "dependencies": []},
                                {"id": "task-2", "order": 2, "status": "pending", "dependencies": ["task-1"]},
                                {"id": "task-3", "order": 3, "status": "pending", "dependencies": ["task-2"]},
                            ]
                        },
                        "run": {
                            "tasks": [
                                {"id": "task-1", "order": 1, "status": "pending", "dependencies": []},
                                {"id": "task-2", "order": 2, "status": "pending", "dependencies": ["task-1"]},
                                {"id": "task-3", "order": 3, "status": "pending", "dependencies": ["task-2"]},
                            ],
                            "activity": {"scheduled": False, "advancesOnItsOwn": False},
                        },
                    }
                },
                "diffs": {"sess-race": {"changed_files": ["stock_reserve/models.py"]}},
            }
            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RealWireOrdewellDaemonHandler)
            httpd.daemon_state = daemon_state  # type: ignore[attr-defined]
            thr = threading.Thread(target=httpd.serve_forever, daemon=True)
            thr.start()
            daemon_url = f"http://127.0.0.1:{httpd.server_address[1]}"
            try:
                guard = ordewell_driver.StageGateGuard(root / "gate.json")
                guard.authorize_stage(stage="task1", operator_token="op-race", base_commit=base)
                boundary = ordewell_driver.OrdewellOrchestrationBoundary(
                    workspace=ws,
                    guard=guard,
                    daemon_url=daemon_url,
                    session_id="sess-race",
                    bearer_token="tok-race",
                    skip_generate_when_loaded=True,
                )

                n_threads = 12
                barrier = threading.Barrier(n_threads)
                results_t1 = []
                results_t2 = []
                res_lock = threading.Lock()

                def _worker(idx: int) -> None:
                    stage = "task1" if idx % 2 == 0 else "task2"
                    barrier.wait(timeout=5.0)
                    out = boundary.execute_bounded_stage(stage, goal=f"Race {stage}")
                    with res_lock:
                        (results_t1 if stage == "task1" else results_t2).append(out)

                threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n_threads)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=15.0)

                t1_passes = [r for r in results_t1 if r["overall_status"] == "PASS_PENDING_REVIEW"]
                t1_blocks = [r for r in results_t1 if r["overall_status"] == "BLOCKED"]
                self.assertEqual(len(t1_passes), 1, results_t1)
                self.assertEqual(len(t1_blocks), 5, results_t1)
                self.assertTrue(all(r["overall_status"] == "BLOCKED" for r in results_t2), results_t2)
                self.assertEqual(daemon_state["dispatched_tasks"], ["task-1"])
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_real_daemon_probe_never_masks_missing_binary_and_readiness_report(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-missing-daemon-") as tmp:
            missing_main = Path(tmp) / "nonexistent" / "main.js"
            probe = ordewell_driver.probe_real_daemon_contract(
                web_server_main=missing_main,
                core_index_js=Path(tmp) / "nonexistent" / "index.js",
            )
            self.assertEqual(probe["status"], "REAL_DAEMON_NOT_VERIFIED")
            self.assertEqual(probe["exit_code"], 1)
            self.assertEqual(probe["model_calls"], 0)

        rep = readiness_report.build_readiness_report(
            web_server_main=Path("/tmp/nonexistent-ordewell/main.js"),
            core_index_js=Path("/tmp/nonexistent-ordewell/index.js"),
            check_network_tls=False,
        )
        self.assertEqual(rep["model_calls"], 0)
        self.assertEqual(rep["ordewell_gate_status"], "ORDEWELL_GATE_VERIFIED")
        self.assertEqual(rep["real_daemon_status"], "REAL_DAEMON_NOT_VERIFIED")
        self.assertEqual(rep["live_prerequisites_status"], "BLOCKED")
        by_id = {c["id"]: c for c in rep["checks"]}
        self.assertEqual(by_id["v2_manifest_hashes"]["status"], "READY")
        self.assertEqual(by_id["allowlist_proxy_unix_connect"]["status"], "READY")
        self.assertEqual(by_id["bwrap_and_timeout_pg_cleanup"]["status"], "READY")
        self.assertEqual(by_id["ordewell_gate_contract"]["status"], "READY")
        self.assertEqual(by_id["ordewell_real_daemon_smoke"]["status"], "NOT_VERIFIED")
        self.assertEqual(by_id["egress_tls_handshake"]["status"], "NOT_VERIFIED")
        self.assertEqual(by_id["isolated_auth_files"]["status"], "BLOCKED")


if __name__ == "__main__":
    unittest.main()
