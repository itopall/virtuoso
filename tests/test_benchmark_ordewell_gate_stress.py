"""Driver-level negative, race, contract and readiness tests for the Ordewell stage gate.

Everything in this module runs against an in-process Python mock of the @ordewell/web@0.13.1 wire
schema (asynchronous run_task, settings read-back, real git integration branches). It proves the
*driver's* behaviour only. Real daemon/process evidence lives in
``test_benchmark_ordewell_real_daemon.py``.
"""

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
import time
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


SAFE_SETTINGS = {
    "autonomousMode": False,
    "run": {"supervisorLevel": "off", "autorun": False, "mergeAtGatesAutomatically": False, "delegationTokens": 0},
}
IDLE = {"starting": False, "running": False, "scheduled": False, "resumable": False, "advancesOnItsOwn": False}
INTEGRATION_BRANCH = "ordewell/abc12345/integration"


def _git(ws: Path, *args: str, env: dict | None = None, stdin: str | None = None) -> str:
    res = subprocess.run(
        ["git", *args], cwd=ws, check=True, capture_output=True, text=True, env=env, input=stdin
    )
    return res.stdout.strip()


def _init_git_repo(ws: Path) -> str:
    _git(ws, "init", "-b", "master")
    _git(ws, "config", "user.email", "bench@virtuoso.local")
    _git(ws, "config", "user.name", "Bench Test")
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "Starter baseline")
    return _git(ws, "rev-parse", "HEAD")


def _land_on_branch(ws: Path, branch: str, files: dict, *, parent: str, renames: dict | None = None) -> str:
    """Commit ``files`` onto ``branch`` with plumbing only (the root checkout is never touched)."""
    with tempfile.TemporaryDirectory(prefix="idx-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        _git(ws, "read-tree", parent, env=env)
        for old, new in (renames or {}).items():
            blob = _git(ws, "rev-parse", f"{parent}:{old}")
            _git(ws, "update-index", "--force-remove", old, env=env)
            _git(ws, "update-index", "--add", "--cacheinfo", f"100644,{blob},{new}", env=env)
        for path, content in files.items():
            if content is None:
                _git(ws, "update-index", "--force-remove", path, env=env)
                continue
            blob = _git(ws, "hash-object", "-w", "--stdin", stdin=content)
            _git(ws, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
        tree = _git(ws, "write-tree", env=env)
    commit = _git(ws, "commit-tree", tree, "-p", parent, "-m", "synthetic landed work")
    _git(ws, "update-ref", f"refs/heads/{branch}", commit)
    return commit


def _tasks(ids=("task-1", "task-2", "task-3")) -> list:
    out = []
    for idx, tid in enumerate(ids):
        out.append(
            {
                "id": tid,
                "order": idx + 1,
                "status": "pending",
                "dependencies": [ids[idx - 1]] if idx else [],
                "subtasks": [],
                "verdict": None,
            }
        )
    return out


def _session(tasks: list | None = None) -> dict:
    return {
        "tasks": tasks if tasks is not None else _tasks(),
        "activity": dict(IDLE),
        "handoff": None,
        "settings": json.loads(json.dumps(SAFE_SETTINGS)),
        "run_settings": {"supervisorLevel": "off", "mergeAtGatesAutomatically": False},
        "complete_after": 0.3,
        "final_status": "completed",
        "on_complete": None,
        "diff_override": None,
    }


class _FaithfulWireDaemonHandler(http.server.BaseHTTPRequestHandler):
    """In-process mock of the @ordewell/web@0.13.1 wire contract with *asynchronous* run_task."""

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

    @staticmethod
    def _payload(sess: dict) -> dict:
        tasks = json.loads(json.dumps(sess["tasks"]))
        return {
            "meta": {"status": "ready"},
            "plan": {"tasks": tasks},
            "run": {
                "tasks": tasks,
                "activity": dict(sess["activity"]),
                "handoff": sess["handoff"],
                "runSettings": dict(sess["run_settings"]),
            },
        }

    def do_GET(self) -> None:  # noqa: N802
        if not self._admit():
            return
        state = self.server.daemon_state  # type: ignore[attr-defined]
        parsed = urllib.parse.urlparse(self.path)
        parts = parsed.path.strip("/").split("/")
        query = urllib.parse.parse_qs(parsed.query)
        with state["lock"]:
            if parsed.path == "/api/server":
                self._send_json(200, {"pid": os.getpid(), "version": "0.13.1"})
                return
            if parsed.path == "/api/settings":
                sid = (query.get("sessionId") or [""])[0]
                state["settings_reads"] = state.get("settings_reads", 0) + 1
                self._send_json(200, state["sessions"][sid]["settings"])
                return
            if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
                self._send_json(200, self._payload(state["sessions"][urllib.parse.unquote(parts[2])]))
                return
            if len(parts) == 5 and parts[:2] == ["api", "plans"] and parts[3:] == ["isolation", "diff"]:
                sess = state["sessions"][urllib.parse.unquote(parts[2])]
                if sess["diff_override"] is not None:
                    self._send_json(200, {"diff": sess["diff_override"]})
                    return
                if not sess["handoff"]:
                    self._send_json(400, {"error": "This plan has no isolated run", "code": "refused"})
                    return
                repo = sess["handoff"]["repos"][0]
                diff = subprocess.run(
                    ["git", "diff", repo["baseRef"], repo["integrationBranch"]],
                    cwd=state["workspace"], capture_output=True, text=True,
                ).stdout
                self._send_json(200, {"diff": diff})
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
            with state["lock"]:
                state["loads"].append(sid)
                body = self._payload(state["sessions"][sid])
            self._send_json(200, {"ok": True, "plan": body["plan"], "run": body["run"]})
            return

        if len(parts) == 4 and parts[:2] == ["api", "plans"] and parts[3] == "execute-command":
            sid = urllib.parse.unquote(parts[2])
            cmd = payload.get("command")
            task_ref = payload.get("task")
            with state["lock"]:
                state["commands"].append((sid, payload))
                sess = state["sessions"][sid]
                if cmd != "run_task" or not task_ref:
                    self._send_json(400, {"error": 'run_task needs "task".', "code": "refused"})
                    return
                target = next((t for t in sess["tasks"] if t["id"] == task_ref), None)
                if target is None:
                    self._send_json(400, {"error": f"Unknown task {task_ref}", "code": "refused"})
                    return
                for dep_id in target.get("dependencies", []):
                    dep = next((t for t in sess["tasks"] if t["id"] == dep_id), None)
                    if dep and dep.get("status") != "completed":
                        self._send_json(400, {"error": f"{task_ref} depends on {dep_id}", "code": "refused"})
                        return
                # Spawn acknowledgement only: the task is in_progress when this returns.
                target["status"] = "in_progress"
                sess["activity"].update({"running": True, "advancesOnItsOwn": True})
                state["dispatched_tasks"].append(task_ref)
                state["dispatch_times"][task_ref] = time.monotonic()

                def _finish(sess=sess, target=target, task_ref=task_ref) -> None:
                    hook = sess.get("on_complete")
                    if hook is not None:
                        hook()
                    with state["lock"]:
                        if target["status"] != "in_progress":
                            return
                        target["status"] = sess["final_status"]
                        if sess["final_status"] == "completed":
                            target["verdict"] = {"outcome": "pass"}
                        sess["activity"].update({"running": False, "advancesOnItsOwn": False})
                        state["completion_times"][task_ref] = time.monotonic()
                        if state.get("inject_scheduled_after_task1") and task_ref == "task-1":
                            sess["activity"]["scheduled"] = True

                if sess["complete_after"] is not None:
                    timer = threading.Timer(sess["complete_after"], _finish)
                    timer.daemon = True
                    timer.start()
            self._send_json(200, {"ok": True, "message": f"Started {task_ref}."})
            return

        if len(parts) == 4 and parts[:2] == ["api", "plans"] and parts[3] == "stop":
            sid = urllib.parse.unquote(parts[2])
            with state["lock"]:
                state["stops"].append(sid)
                sess = state["sessions"][sid]
                for t in sess["tasks"]:
                    if t["status"] == "in_progress" and state.get("stop_kills", True):
                        t["status"] = "failed"
                        sess["activity"].update({"running": False, "advancesOnItsOwn": False})
            self._send_json(200, {"status": "stopped"})
            return

        self._send_json(404, {"error": "not found"})


class _MockDaemon:
    def __init__(self, workspace: Path, sessions: dict, token: str = "tok-secret-v0131") -> None:
        self.state = {
            "lock": threading.RLock(),
            "bearer_token": token,
            "workspace": str(workspace),
            "loads": [],
            "commands": [],
            "dispatched_tasks": [],
            "dispatch_times": {},
            "completion_times": {},
            "stops": [],
            "sessions": sessions,
        }
        self.token = token
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FaithfulWireDaemonHandler)
        self.httpd.daemon_state = self.state  # type: ignore[attr-defined]
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_MockDaemon":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class _Fixture:
    """Starter workspace (git) + bound gate + boundary factory against the faithful mock."""

    def __init__(self, tmp: str, sessions: dict | None = None) -> None:
        self.root = Path(tmp).resolve()
        self.ws = self.root / "ws"
        shutil.copytree(STARTER_DIR, self.ws, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.base = _init_git_repo(self.ws)
        self.sessions = sessions if sessions is not None else {"sess": _session()}
        self.daemon = _MockDaemon(self.ws, self.sessions)
        self.guard = ordewell_driver.StageGateGuard(self.root / "gate" / "gate.json")
        self._tok = 0

    def token(self) -> str:
        self._tok += 1
        return f"op-token-{self._tok}"

    def authorize(self, stage: str = "task1", base: str | None = None, sid: str = "sess") -> None:
        self.guard.authorize_stage(
            stage=stage, operator_token=self.token(), base_commit=base or self.base,
            workspace=self.ws, session_id=sid,
        )

    def boundary(self, sid: str = "sess", **kwargs) -> ordewell_driver.OrdewellOrchestrationBoundary:
        params = dict(
            workspace=self.ws,
            guard=self.guard,
            daemon_url=self.daemon.url,
            session_id=sid,
            bearer_token=self.daemon.token,
            skip_generate_when_loaded=True,
            timeout_seconds=10.0,
            poll_interval_seconds=0.05,
            liveness_probe_seconds=0.5,
        )
        params.update(kwargs)
        return ordewell_driver.OrdewellOrchestrationBoundary(**params)

    def isolate(self, sid: str = "sess", branch: str = INTEGRATION_BRANCH, base: str | None = None) -> None:
        base = base or self.base
        _git(self.ws, "update-ref", f"refs/heads/{branch}", base)
        self.sessions[sid]["handoff"] = {
            "repos": [{"path": ".", "integrationBranch": branch, "baseRef": base, "baseBranch": "master", "landed": []}],
            "landed": [],
        }


class OrdewellGateStressAndContractTests(unittest.TestCase):
    # ------------------------------------------------------------------ HIGH-1
    def test_run_task_ack_is_not_success_until_terminal_state_is_observed(self) -> None:
        """HIGH-1: run_task returns on spawn; PASS_PENDING_REVIEW only after terminal + quiescent."""
        with tempfile.TemporaryDirectory(prefix="ow-async-") as tmp:
            fx = _Fixture(tmp)
            sess = fx.sessions["sess"]
            sess["complete_after"] = 1.2
            marker = fx.root / "work.done"
            sess["on_complete"] = lambda: marker.write_text("done")
            fx.isolate()
            with fx.daemon as daemon:
                fx.authorize()
                t0 = time.monotonic()
                res = fx.boundary().execute_bounded_stage("task1", goal="Stage 1")
                elapsed = time.monotonic() - t0
                self.assertEqual(res["overall_status"], "PASS_PENDING_REVIEW", res)
                self.assertGreaterEqual(elapsed, 1.2)
                self.assertTrue(marker.is_file(), "stage reported success before the delayed work finished")
                self.assertGreater(daemon.state["completion_times"]["task-1"], daemon.state["dispatch_times"]["task-1"])
                self.assertIn("terminal_state_confirmed", [t["to"] for t in res["stage_transitions"]])
                self.assertEqual(daemon.state["commands"][0][1], {"command": "run_task", "task": "task-1"})
                self.assertEqual(daemon.state["dispatched_tasks"], ["task-1"])
                # review-pending hold: both re-entry and Task 2 are refused with zero dispatch.
                self.assertEqual(fx.boundary().execute_bounded_stage("task1", goal="again")["overall_status"], "BLOCKED")
                self.assertEqual(fx.boundary().execute_bounded_stage("task2", goal="early")["overall_status"], "BLOCKED")
                self.assertEqual(daemon.state["dispatched_tasks"], ["task-1"])

    def test_failed_timeout_and_unknown_terminal_states_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-fail-") as tmp:
            fx = _Fixture(tmp, {"s-fail": _session(), "s-hang": _session(), "s-zombie": _session()})
            fx.sessions["s-fail"]["final_status"] = "failed"
            fx.sessions["s-hang"]["complete_after"] = None
            fx.sessions["s-zombie"]["complete_after"] = None
            with fx.daemon as daemon:
                guard_a = ordewell_driver.StageGateGuard(fx.root / "gate-a" / "gate.json")
                guard_a.authorize_stage(stage="task1", operator_token="a1", base_commit=fx.base, workspace=fx.ws, session_id="s-fail")
                r_fail = fx.boundary("s-fail", guard=guard_a, allow_no_isolation_diff=True).execute_bounded_stage("task1", goal="g")
                self.assertEqual(r_fail["overall_status"], "BLOCKED", r_fail)
                self.assertEqual(r_fail["task_status"], "failed")
                self.assertEqual(r_fail["background_state"], "not_running:failed")
                self.assertFalse(guard_a.verify_can_enter_stage("task1")[0])

                # Timeout: stop is issued and the daemon confirms the work is gone.
                guard_b = ordewell_driver.StageGateGuard(fx.root / "gate-b" / "gate.json")
                guard_b.authorize_stage(stage="task1", operator_token="b1", base_commit=fx.base, workspace=fx.ws, session_id="s-hang")
                r_hang = fx.boundary("s-hang", guard=guard_b, timeout_seconds=0.6).execute_bounded_stage("task1", goal="g")
                self.assertEqual(r_hang["overall_status"], "BLOCKED", r_hang)
                self.assertTrue(r_hang["timed_out"])
                self.assertTrue(r_hang["stop_issued"])
                self.assertEqual(r_hang["background_state"], "not_running:failed")
                self.assertIn("s-hang", daemon.state["stops"])

                # Timeout where stop does NOT end the work: reported as still running, never as success.
                daemon.state["stop_kills"] = False
                guard_c = ordewell_driver.StageGateGuard(fx.root / "gate-c" / "gate.json")
                guard_c.authorize_stage(stage="task1", operator_token="c1", base_commit=fx.base, workspace=fx.ws, session_id="s-zombie")
                r_zombie = fx.boundary("s-zombie", guard=guard_c, timeout_seconds=0.6).execute_bounded_stage("task1", goal="g")
                self.assertEqual(r_zombie["overall_status"], "BLOCKED")
                self.assertEqual(r_zombie["background_state"], "still_running:in_progress")
                # In all three cases the gate is closed and nothing became review-pending.
                for guard in (guard_a, guard_b, guard_c):
                    data = json.loads(guard.gate_file.read_text(encoding="utf-8"))
                    self.assertIsNone(data["pending_review"])
                    self.assertIsNone(data["authorized"])
                    self.assertEqual(data["last_failure"]["stage"], "task1")

    def test_post_spawn_disconnect_reports_unknown_background_state(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-disc-") as tmp:
            fx = _Fixture(tmp)
            fx.sessions["sess"]["complete_after"] = None
            fx.daemon.__enter__()
            closed = False
            try:
                fx.authorize()
                boundary = fx.boundary(timeout_seconds=5.0)

                def _drop() -> None:
                    fx.daemon.httpd.shutdown()
                    fx.daemon.httpd.server_close()

                killer = threading.Timer(0.4, _drop)
                killer.start()
                res = boundary.execute_bounded_stage("task1", goal="g")
                killer.join()
                closed = True
                self.assertEqual(res["overall_status"], "BLOCKED", res)
                self.assertTrue(res["command_dispatched"])
                self.assertFalse(res["stop_issued"])
                self.assertEqual(res["background_state"], "unknown_daemon_unreachable")
                self.assertFalse(fx.guard.verify_can_enter_stage("task1")[0])
            finally:
                if not closed:
                    fx.daemon.__exit__()

    # ------------------------------------------------------------------ HIGH-2
    def test_unsafe_effective_settings_block_before_any_dispatch(self) -> None:
        cases = {
            "supervisor_act": lambda s: s["run"].update(supervisorLevel="act"),
            "supervisor_watch": lambda s: s["run"].update(supervisorLevel="watch"),
            "autorun": lambda s: s["run"].update(autorun=True),
            "merge_at_gates": lambda s: s["run"].update(mergeAtGatesAutomatically=True),
            "autonomous_full": lambda s: s.update(autonomousMode=True),
            "delegation": lambda s: s["run"].update(delegationTokens=5000),
            "run_missing": lambda s: s.pop("run"),
        }
        with tempfile.TemporaryDirectory(prefix="ow-settings-") as tmp:
            fx = _Fixture(tmp, {name: _session() for name in cases})
            for name, mutate in cases.items():
                mutate(fx.sessions[name]["settings"])
            with fx.daemon as daemon:
                for name in cases:
                    guard = ordewell_driver.StageGateGuard(fx.root / f"gate-{name}" / "gate.json")
                    guard.authorize_stage(stage="task1", operator_token="t", base_commit=fx.base, workspace=fx.ws, session_id=name)
                    res = fx.boundary(name, guard=guard).execute_bounded_stage("task1", goal="g")
                    self.assertEqual(res["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION", (name, res))
                    self.assertFalse(res["command_dispatched"], name)
                    # A pre-dispatch refusal does not consume the authorization.
                    self.assertTrue(guard.verify_can_enter_stage("task1")[0], name)
                self.assertEqual(daemon.state["dispatched_tasks"], [])
                self.assertGreaterEqual(daemon.state["settings_reads"], len(cases))

    def test_session_level_autoprogression_signals_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-sched-") as tmp:
            fx = _Fixture(tmp, {"s-sched": _session(), "s-act": _session(), "s-mid": _session(), "s-set": _session()})
            fx.sessions["s-sched"]["activity"]["scheduled"] = True
            fx.sessions["s-act"]["run_settings"]["supervisorLevel"] = "act"
            with fx.daemon as daemon:
                for sid in ("s-sched", "s-act"):
                    guard = ordewell_driver.StageGateGuard(fx.root / f"g-{sid}" / "gate.json")
                    guard.authorize_stage(stage="task1", operator_token="t", base_commit=fx.base, workspace=fx.ws, session_id=sid)
                    res = fx.boundary(sid, guard=guard).execute_bounded_stage("task1", goal="g")
                    self.assertEqual(res["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION", res)
                    self.assertTrue(res["stop_issued"])
                self.assertEqual(daemon.state["dispatched_tasks"], [])

                # Scheduler turns on after Task 1 settles -> detected, stopped, never review-pending.
                daemon.state["inject_scheduled_after_task1"] = True
                guard = ordewell_driver.StageGateGuard(fx.root / "g-mid" / "gate.json")
                guard.authorize_stage(stage="task1", operator_token="t", base_commit=fx.base, workspace=fx.ws, session_id="s-mid")
                res = fx.boundary("s-mid", guard=guard, allow_no_isolation_diff=True).execute_bounded_stage("task1", goal="g")
                self.assertEqual(res["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION", res)
                self.assertIn("s-mid", daemon.state["stops"])
                daemon.state["inject_scheduled_after_task1"] = False

                # Settings flipped to act while Task 1 runs -> caught by the post-terminal read-back.
                sess = fx.sessions["s-set"]
                sess["on_complete"] = lambda: sess["settings"]["run"].update(supervisorLevel="act")
                guard = ordewell_driver.StageGateGuard(fx.root / "g-set" / "gate.json")
                guard.authorize_stage(stage="task1", operator_token="t", base_commit=fx.base, workspace=fx.ws, session_id="s-set")
                res = fx.boundary("s-set", guard=guard, allow_no_isolation_diff=True).execute_bounded_stage("task1", goal="g")
                self.assertEqual(res["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION", res)
                self.assertIn("supervisorLevel", res["reason"])
                self.assertFalse(guard.verify_can_enter_stage("task2")[0])

    def test_client_allowlist_refuses_every_other_command_and_route(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-allow-") as tmp:
            fx = _Fixture(tmp)
            with fx.daemon as daemon:
                noauth = ordewell_driver.OrdewellDaemonClient(daemon.url)
                with self.assertRaisesRegex(RuntimeError, "HTTP 401"):
                    noauth.get_server()
                client = ordewell_driver.OrdewellDaemonClient(daemon.url, bearer_token=daemon.token)
                self.assertEqual(ordewell_driver.OrdewellDaemonClient.ALLOWED_COMMANDS, frozenset({"run_task"}))
                required = {
                    "run_plan", "execute_plan", "approve_review", "force_start", "retry_task", "run_script",
                    "answer_approval", "answer_checkpoint", "merge_all", "skip_task", "mark_complete",
                }
                self.assertTrue(required <= ordewell_driver.OrdewellDaemonClient.FORBIDDEN_COMMANDS)
                for cmd in sorted(ordewell_driver.OrdewellDaemonClient.FORBIDDEN_COMMANDS) + ["made_up_command", ""]:
                    with self.assertRaises(PermissionError, msg=cmd):
                        client.execute_command("sess", command=cmd, workspace=str(fx.ws), task_ref="task-2")
                    with self.assertRaises(PermissionError, msg=cmd):
                        client._request("POST", "/api/plans/sess/execute-command", {"command": cmd, "task": "task-2"})
                with self.assertRaises(PermissionError):
                    client.execute_command("sess", command="run_task", workspace=str(fx.ws))
                for method, route in (
                    ("POST", "/api/plans/sess/execute"),
                    ("POST", "/api/plans/sess/review/approve"),
                    ("POST", "/api/plans/sess/isolation/merge"),
                    ("POST", "/api/plans/sess/isolation/run-without"),
                    ("POST", "/api/plans/sess/tasks/task-2/commands"),
                    ("POST", "/api/plans/sess/tasks"),
                    ("PUT", "/api/plans/sess/tasks/task-2"),
                    ("POST", "/api/plans/sess/escalations/answer"),
                    ("POST", "/api/plans/sess/converse/message"),
                    ("POST", "/api/approvals/sess/appr-1"),
                    ("PATCH", "/api/settings"),
                    ("POST", "/api/git/commit"),
                    ("GET", "/api/plans/sess/isolation/diff/../../execute"),
                ):
                    with self.assertRaises(PermissionError, msg=route):
                        client._request(method, route, {"run": {"supervisorLevel": "act"}})
                with self.assertRaises(PermissionError):
                    client.generate_plan("sess", goal="g", workspace=str(fx.ws), stage="task1")
                self.assertFalse(hasattr(client, "merge_run"))
                self.assertEqual(daemon.state["commands"], [])
                # A real-daemon mode boundary can never be built to call the planner.
                with self.assertRaises(ValueError):
                    fx.boundary(skip_generate_when_loaded=False, execution_mode="real_daemon")

    def test_daemon_token_file_must_be_private(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-token-") as tmp:
            root = Path(tmp).resolve()
            private = root / "private"
            private.mkdir(mode=0o700)
            tok = private / "server.token"
            tok.write_text("secret-token\n", encoding="utf-8")
            tok.chmod(0o600)
            self.assertIsNone(ordewell_driver.validate_private_token_file(tok))
            tok.chmod(0o644)
            self.assertIn("readable", ordewell_driver.validate_private_token_file(tok))
            tok.chmod(0o600)
            link = private / "link.token"
            link.symlink_to(tok)
            self.assertIn("symlink", ordewell_driver.validate_private_token_file(link))
            client = ordewell_driver.OrdewellDaemonClient("http://127.0.0.1:9", token_file=link)
            with self.assertRaisesRegex(PermissionError, "BLOCKED_UNSAFE_DAEMON_TOKEN"):
                client.get_server()
            private.chmod(0o755)
            self.assertIn("owner-only", ordewell_driver.validate_private_token_file(tok))
            private.chmod(0o700)

    # ------------------------------------------------------------------ HIGH-3
    def test_isolated_integration_diff_passes_with_clean_root_checkout(self) -> None:
        """HIGH-3: a valid integration-branch diff must NOT be rejected because the root is clean."""
        with tempfile.TemporaryDirectory(prefix="ow-iso-") as tmp:
            fx = _Fixture(tmp)
            fx.isolate()
            sess = fx.sessions["sess"]
            sess["on_complete"] = lambda: _land_on_branch(
                fx.ws, INTEGRATION_BRANCH,
                {"stock_reserve/models.py": "# stage 1 landed\n", "tests/test_models.py": "# new test\n"},
                parent=fx.base,
            )
            with fx.daemon:
                fx.authorize()
                res = fx.boundary().execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(res["overall_status"], "PASS_PENDING_REVIEW", res)
                self.assertEqual(res["changed_files"], ["stock_reserve/models.py", "tests/test_models.py"])
                self.assertEqual(res["isolation"], "isolated_worktree")
                self.assertEqual(res["evidence"]["base_ref"], fx.base)
                self.assertTrue(res["evidence"]["root_clean"])
                self.assertFalse(res["auto_merged"])
                # The root checkout really is clean and unmoved.
                self.assertEqual(_git(fx.ws, "status", "--porcelain"), "")
                self.assertEqual(_git(fx.ws, "rev-parse", "HEAD"), fx.base)

    def _run_isolated_negative(self, tmp: str, prepare, **boundary_kwargs) -> dict:
        fx = _Fixture(tmp)
        fx.isolate()
        prepare(fx)
        with fx.daemon:
            fx.authorize()
            res = fx.boundary(**boundary_kwargs).execute_bounded_stage("task1", goal="Stage 1")
        self.assertNotEqual(res["overall_status"], "PASS_PENDING_REVIEW", res)
        self.assertFalse(fx.guard.verify_can_enter_stage("task2")[0])
        self.assertIsNone(json.loads(fx.guard.gate_file.read_text(encoding="utf-8"))["pending_review"])
        return res

    def test_isolated_diff_negative_controls_fail_closed(self) -> None:
        def land(fx, files, **kw):
            return _land_on_branch(fx.ws, INTEGRATION_BRANCH, files, parent=fx.base, **kw)

        with tempfile.TemporaryDirectory(prefix="ow-neg-scope-") as tmp:
            res = self._run_isolated_negative(tmp, lambda fx: land(fx, {"stock_reserve/server.py": "# leak\n"}))
            self.assertEqual(res["violations"], ["stock_reserve/server.py"])

        with tempfile.TemporaryDirectory(prefix="ow-neg-dirty-") as tmp:
            def prep_dirty(fx):
                land(fx, {"stock_reserve/models.py": "# ok\n"})
                (fx.ws / "stock_reserve" / "models.py").write_text("# root edited\n", encoding="utf-8")
            res = self._run_isolated_negative(tmp, prep_dirty)
            self.assertIn("ROOT_WORKTREE_DIRTY", res["reason"])
            self.assertEqual(res["root_dirty"], ["stock_reserve/models.py"])

        with tempfile.TemporaryDirectory(prefix="ow-neg-untracked-") as tmp:
            def prep_untracked(fx):
                land(fx, {"stock_reserve/models.py": "# ok\n"})
                (fx.ws / "stray_untracked.txt").write_text("x\n", encoding="utf-8")
            res = self._run_isolated_negative(tmp, prep_untracked)
            self.assertEqual(res["root_dirty"], ["stray_untracked.txt"])

        with tempfile.TemporaryDirectory(prefix="ow-neg-mismatch-") as tmp:
            def prep_mismatch(fx):
                land(fx, {"stock_reserve/models.py": "# ok\n", "tests/test_models.py": "# hidden\n"})
                fx.sessions["sess"]["diff_override"] = (
                    "diff --git a/stock_reserve/models.py b/stock_reserve/models.py\n"
                    "--- a/stock_reserve/models.py\n+++ b/stock_reserve/models.py\n@@ -1 +1 @@\n-x\n+y\n"
                )
            res = self._run_isolated_negative(tmp, prep_mismatch)
            self.assertEqual(res["mismatch"]["independent_only"], ["tests/test_models.py"])

        with tempfile.TemporaryDirectory(prefix="ow-neg-rename-") as tmp:
            # A rename out of scope cannot hide behind rename detection: both paths are audited.
            res = self._run_isolated_negative(
                tmp, lambda fx: land(fx, {}, renames={"stock_reserve/models.py": "stock_reserve/renamed_models.py"})
            )
            self.assertEqual(res["violations"], ["stock_reserve/renamed_models.py"])

        with tempfile.TemporaryDirectory(prefix="ow-neg-quoted-") as tmp:
            res = self._run_isolated_negative(tmp, lambda fx: land(fx, {'evil"name\tx.py': "x\n"}))
            self.assertIn("DAEMON_DIFF_UNPARSEABLE", res["reason"])

        with tempfile.TemporaryDirectory(prefix="ow-neg-headmoved-") as tmp:
            def prep_merge(fx):
                tip = land(fx, {"stock_reserve/models.py": "# ok\n"})
                # Unreviewed merge into the checked-out branch while the task runs.
                fx.sessions["sess"]["on_complete"] = lambda: _git(fx.ws, "merge", "--ff-only", tip)
            res = self._run_isolated_negative(tmp, prep_merge)
            self.assertIn("ROOT_HEAD_MOVED", res["reason"])

        ref_cases = {
            "symbolic_base": lambda repo, fx: repo.update(baseRef="HEAD"),
            "short_base": lambda repo, fx: repo.update(baseRef=fx.base[:12]),
            "foreign_branch": lambda repo, fx: repo.update(integrationBranch="master"),
            "traversal_branch": lambda repo, fx: repo.update(integrationBranch="ordewell/../integration"),
            "missing_branch": lambda repo, fx: repo.update(integrationBranch="ordewell/ffffffff/integration"),
            "unknown_base": lambda repo, fx: repo.update(baseRef="0" * 39 + "1"),
            "nested_repo": lambda repo, fx: repo.update(path="vendor/sub"),
            "wrong_base_branch": lambda repo, fx: repo.update(baseBranch="develop"),
        }
        for name, mutate in ref_cases.items():
            with tempfile.TemporaryDirectory(prefix=f"ow-neg-{name}-") as tmp:
                def prep_ref(fx, mutate=mutate):
                    land(fx, {"stock_reserve/models.py": "# ok\n"})
                    mutate(fx.sessions["sess"]["handoff"]["repos"][0], fx)
                res = self._run_isolated_negative(tmp, prep_ref)
                self.assertEqual(res["overall_status"], "BLOCKED", (name, res))
                self.assertRegex(res["reason"], "UNKNOWN_OR_DETACHED_REF|UNSUPPORTED_ISOLATION_LAYOUT", name)

        with tempfile.TemporaryDirectory(prefix="ow-neg-detached-") as tmp:
            def prep_detached(fx):
                land(fx, {"stock_reserve/models.py": "# ok\n"})
                _git(fx.ws, "checkout", "--detach", fx.base)
            res = self._run_isolated_negative(tmp, prep_detached)
            self.assertIn("root checkout HEAD is detached", res["reason"])

        with tempfile.TemporaryDirectory(prefix="ow-neg-shared-") as tmp:
            # No isolated run at all and shared-root execution not explicitly allowed -> refused.
            fx = _Fixture(tmp)
            with fx.daemon:
                fx.authorize()
                res = fx.boundary().execute_bounded_stage("task1", goal="g")
            self.assertEqual(res["overall_status"], "BLOCKED")
            self.assertIn("NO_ISOLATED_RUN", res["reason"])

    def test_diff_header_parser_and_path_safety(self) -> None:
        parse = ordewell_driver.parse_unified_diff_paths
        text = (
            "diff --git a/a.py b/a.py\nindex 1..2 100644\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n"
            "--- a/forged_in_hunk.py\n+++ b/forged_in_hunk.py\n"
            "diff --git a/old name.py b/new name.py\nsimilarity index 100%\nrename from old name.py\nrename to new name.py\n"
            "diff --git a/mode.sh b/mode.sh\nold mode 100644\nnew mode 100755\n"
            "diff --git a/new.py b/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+x\n"
        )
        paths, errors = parse(text)
        self.assertEqual(errors, [])
        self.assertEqual(paths, ["a.py", "mode.sh", "new name.py", "new.py", "old name.py"])
        self.assertEqual(parse('diff --git "a/q\\"x" "b/q\\"x"\n')[1], ["quoted_path_in_diff_header", "unparseable_diff_header"])
        self.assertEqual(parse("# sub: branch against base\ndiff --git a/x b/x\n")[1], ["multi_repo_diff_section"])
        safe = ordewell_driver.is_safe_relative_path
        for good in ("README.md", "stock_reserve/models.py", "a b/c.py"):
            self.assertTrue(safe(good), good)
        for bad in ("", "/etc/passwd", "../x", "a/../../x", "a//b", "./a", ".git/config", "a/.GIT/hooks/x",
                    "-rf", "~/x", "a\\b", "a\nb", "a\x00b", 'a"b', 42):
            self.assertFalse(safe(bad), repr(bad))
        guard = ordewell_driver.StageGateGuard(Path(tempfile.gettempdir()) / "unused-gate-dir-x" / "gate.json")
        self.assertEqual(
            guard.audit_changed_files("task1", ["stock_reserve/models.py", "../stock_reserve/models.py"]),
            (False, ["../stock_reserve/models.py"]),
        )

    # ------------------------------------------------------------------ MEDIUM-1: mapping
    def test_uuid_and_slug_task_ids_map_from_plan_order_and_unknown_shapes_fail_closed(self) -> None:
        uuid_ids = ("9f8e7d6c-5b4a-4c3d-8e2f-1a0b9c8d7e6f", "plan_task_http-api", "c0ffee00-0000-4000-8000-000000000003")
        with tempfile.TemporaryDirectory(prefix="ow-uuid-") as tmp:
            fx = _Fixture(tmp, {"sess": _session(_tasks(uuid_ids))})
            with fx.daemon as daemon:
                fx.authorize()
                res = fx.boundary(allow_no_isolation_diff=True).execute_bounded_stage("task1", goal="g")
                self.assertEqual(res["overall_status"], "PASS_PENDING_REVIEW", res)
                self.assertEqual(daemon.state["commands"][0][1], {"command": "run_task", "task": uuid_ids[0]})
                self.assertEqual(res["isolation"], "shared_root")

        def bad(mutate, expect, **kwargs):
            with tempfile.TemporaryDirectory(prefix="ow-map-") as tmp:
                tasks = _tasks(uuid_ids)
                mutate(tasks)
                fx = _Fixture(tmp, {"sess": _session(tasks)})
                with fx.daemon as daemon:
                    fx.authorize()
                    res = fx.boundary(allow_no_isolation_diff=True, **kwargs).execute_bounded_stage("task1", goal="g")
                    self.assertNotEqual(res["overall_status"], "PASS_PENDING_REVIEW", res)
                    self.assertIn(expect, res["reason"])
                    self.assertEqual(daemon.state["dispatched_tasks"], [], expect)

        bad(lambda t: t[1].update(dependencies=[]), "task2:pending:unconstrained")
        bad(lambda t: t[2].update(dependencies=[uuid_ids[0]]), "task3:pending:unconstrained")
        bad(lambda t: t.append({"id": "extra", "order": 4, "status": "pending", "dependencies": []}), "too_many_tasks")
        bad(lambda t: t[1].update(order=1), "missing_or_duplicate_order")
        bad(lambda t: t[1].update(id="bad id with spaces"), "unknown_task_id")
        bad(lambda t: t[1].update(id=uuid_ids[0]), "duplicate_task_ids")
        bad(lambda t: t[0].update(dependencies=["someone-else"]), "foreign_dependency")
        bad(lambda t: t[0].update(subtasks=[{"id": "sub"}]), "subtasks_present")
        bad(lambda t: t[0].update(status="in_progress"), "task_already_started")
        bad(lambda t: t[0].update(status="completed"), "task_already_started")
        bad(lambda t: t[1].update(status="in_progress"), "task2:in_progress")
        bad(lambda t: t[1].update(status="completed"), "task2:completed")
        bad(lambda t: t[2].update(status="weird"), "task3:weird")
        bad(lambda t: None, "operator_stage_task_ids_mismatch",
            stage_task_ids={"task1": uuid_ids[1], "task2": uuid_ids[0], "task3": uuid_ids[2]})

    # ------------------------------------------------------------------ MEDIUM-1: guard
    def test_stage_gate_requires_sequential_accept_context_and_fresh_tokens(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-guard-") as tmp:
            root = Path(tmp).resolve()
            gate = root / "gate" / "gate.json"
            guard = ordewell_driver.StageGateGuard(gate)
            err = ordewell_driver.StageGateError
            # Task 2/3 can never be authorized first.
            for stage in ("task2", "task3"):
                with self.assertRaises(err):
                    guard.authorize_stage(stage=stage, operator_token=f"skip-{stage}", base_commit="c0")
            guard.authorize_stage(stage="task1", operator_token="t1", base_commit="c0", workspace=root / "ws", session_id="plan-A")
            self.assertTrue(guard.verify_can_enter_stage("task1", workspace=root / "ws", session_id="plan-A", head_commit="c0")[0])
            # Cross-workspace / cross-plan / wrong snapshot are refused.
            self.assertFalse(guard.verify_can_enter_stage("task1", workspace=root / "other", session_id="plan-A")[0])
            self.assertFalse(guard.verify_can_enter_stage("task1", workspace=root / "ws", session_id="plan-B")[0])
            self.assertFalse(guard.verify_can_enter_stage("task1", workspace=root / "ws", session_id="plan-A", head_commit="c9")[0])
            ok, _msg, lease = guard.begin_stage_execution("task1", workspace=root / "other", session_id="plan-A")
            self.assertFalse(ok)
            self.assertIsNone(lease)
            with self.assertRaises(err):
                guard.authorize_stage(stage="task1", operator_token="t1x", base_commit="c0", workspace=root / "other")
            # Nothing is pending yet: ACCEPT is refused, and a pending marker cannot be forged.
            with self.assertRaises(err):
                guard.accept_review(stage="task1", operator_token="acc-early", accepted_commit="c1")
            with self.assertRaises(err):
                guard.mark_stage_pending_review("task1")
            with self.assertRaises(err):
                guard.complete_stage_pending_review("task1", "forged-lease")

            # begin = atomic verify + one-shot consume; a second begin gets nothing.
            ok, _msg, lease = guard.begin_stage_execution("task1", workspace=root / "ws", session_id="plan-A", head_commit="c0")
            self.assertTrue(ok)
            self.assertEqual(guard.begin_stage_execution("task1", workspace=root / "ws", session_id="plan-A")[0], False)
            # In flight: Task 2 cannot be authorized or accepted.
            with self.assertRaises(err):
                guard.authorize_stage(stage="task2", operator_token="t2-early", base_commit="c0")
            with self.assertRaises(err):
                guard.accept_review(stage="task1", operator_token="acc-inflight", accepted_commit="c1")
            with self.assertRaises(err):
                guard.complete_stage_pending_review("task1", "wrong-lease")
            guard.complete_stage_pending_review("task1", lease, evidence={"changed_files": []})

            # Review pending: still no Task 2 until an explicit ACCEPT.
            self.assertFalse(guard.verify_can_enter_stage("task2")[0])
            with self.assertRaises(err):
                guard.authorize_stage(stage="task2", operator_token="t2-pending", base_commit="c1")
            # ACCEPT from the wrong plan / with a replayed token is refused.
            with self.assertRaises(err):
                guard.accept_review(stage="task1", operator_token="acc-x", accepted_commit="c1", session_id="plan-B")
            with self.assertRaises(err):
                guard.accept_review(stage="task1", operator_token="t1", accepted_commit="c1")
            with self.assertRaises(err):
                guard.accept_review(stage="task2", operator_token="acc-wrong-stage", accepted_commit="c1")
            guard.accept_review(stage="task1", operator_token="acc-1", accepted_commit="c1")

            # Task 2 only from the accepted snapshot, with a fresh token, and task3 still locked.
            with self.assertRaises(err):
                guard.authorize_stage(stage="task2", operator_token="t2-wrong-base", base_commit="c0")
            for replay in ("t1", "acc-1"):
                with self.assertRaises(err):
                    guard.authorize_stage(stage="task2", operator_token=replay, base_commit="c1")
            with self.assertRaises(err):
                guard.authorize_stage(stage="task3", operator_token="t3-early", base_commit="c1")
            with self.assertRaises(err):
                guard.authorize_stage(stage="task1", operator_token="t1-again", base_commit="c0")
            guard.authorize_stage(stage="task2", operator_token="t2", base_commit="c1")

            # State persists across a restart (new guard object, same file).
            restarted = ordewell_driver.StageGateGuard(gate)
            self.assertTrue(restarted.verify_can_enter_stage("task2", workspace=root / "ws", session_id="plan-A", head_commit="c1")[0])
            self.assertFalse(restarted.verify_can_enter_stage("task2", session_id="plan-B")[0])
            data = json.loads(gate.read_text(encoding="utf-8"))
            self.assertEqual(data["reviewed_stages"], ["task1"])
            for secret in ("acc-1", "t2-wrong-base", "op-token"):  # only token hashes are stored
                self.assertNotIn(secret, json.dumps(data))
            self.assertEqual(gate.stat().st_mode & 0o777, 0o600)
            self.assertEqual(gate.parent.stat().st_mode & 0o777, 0o700)

    def test_stage_gate_storage_is_symlink_and_tamper_safe(self) -> None:
        err = ordewell_driver.StageGateError
        with tempfile.TemporaryDirectory(prefix="ow-guard-fs-") as tmp:
            root = Path(tmp).resolve()
            victim = root / "victim.txt"
            victim.write_text("do not touch\n", encoding="utf-8")

            # Symlinked lock file is refused (O_NOFOLLOW) and the target is untouched.
            d1 = root / "d1"
            d1.mkdir(mode=0o700)
            (d1 / ".gate.json.lock").symlink_to(victim)
            g1 = ordewell_driver.StageGateGuard(d1 / "gate.json")
            with self.assertRaises(err):
                g1.authorize_stage(stage="task1", operator_token="t", base_commit="c0")
            self.assertEqual(g1.verify_can_enter_stage("task1")[0], False)
            self.assertEqual(g1.begin_stage_execution("task1")[0], False)
            self.assertEqual(victim.read_text(encoding="utf-8"), "do not touch\n")

            # Symlinked gate file is refused on read.
            d2 = root / "d2"
            d2.mkdir(mode=0o700)
            forged = root / "forged.json"
            forged.write_text(json.dumps({"schema_version": 3, "authorized": {"stage": "task2", "base_commit": "x"},
                                          "accepted": [{"stage": "task1", "accepted_commit": "x"}]}), encoding="utf-8")
            (d2 / "gate.json").symlink_to(forged)
            g2 = ordewell_driver.StageGateGuard(d2 / "gate.json")
            ok, msg = g2.verify_can_enter_stage("task2")
            self.assertFalse(ok)
            self.assertIn("cannot open stage gate file safely", msg)
            self.assertEqual(g2.begin_stage_execution("task2")[0], False)

            # Group/world-writable gate directory is refused.
            d3 = root / "d3"
            d3.mkdir()
            d3.chmod(0o777)
            g3 = ordewell_driver.StageGateGuard(d3 / "gate.json")
            with self.assertRaises(err):
                g3.authorize_stage(stage="task1", operator_token="t", base_commit="c0")
            self.assertFalse((d3 / "gate.json").exists())

            # Corrupt / old-schema / hard-linked state fails closed instead of crashing or opening.
            d4 = root / "d4"
            d4.mkdir(mode=0o700)
            g4 = ordewell_driver.StageGateGuard(d4 / "gate.json")
            for bad in ("{not json", json.dumps({"schema_version": 2, "authorized_stage": "task2"}), "[]"):
                (d4 / "gate.json").write_text(bad, encoding="utf-8")
                (d4 / "gate.json").chmod(0o600)
                self.assertFalse(g4.verify_can_enter_stage("task2")[0])
                self.assertEqual(g4.begin_stage_execution("task2")[0], False)
                with self.assertRaises(err):
                    g4.authorize_stage(stage="task1", operator_token="t", base_commit="c0")
            (d4 / "gate.json").unlink()
            g4.authorize_stage(stage="task1", operator_token="t-ok", base_commit="c0")
            os.link(d4 / "gate.json", d4 / "hardlink.json")
            self.assertFalse(g4.verify_can_enter_stage("task1")[0])

    def test_crash_after_dispatch_leaves_stage_closed_until_reauthorized(self) -> None:
        """A process that dies while holding the lock + lease must not leave the gate open."""
        with tempfile.TemporaryDirectory(prefix="ow-crash-") as tmp:
            root = Path(tmp).resolve()
            gate = root / "gate" / "gate.json"
            guard = ordewell_driver.StageGateGuard(gate)
            guard.authorize_stage(stage="task1", operator_token="t1", base_commit="c0")
            crasher = (
                "import os, sys; sys.path.insert(0, sys.argv[1]); import ordewell_driver as d\n"
                "g = d.StageGateGuard(sys.argv[2])\n"
                "with g.exclusive_lock():\n"
                "    ok, msg, lease = g.begin_stage_execution('task1')\n"
                "    assert ok, msg\n"
                "    os._exit(137)  # simulated crash mid-stage, lock held\n"
            )
            res = subprocess.run([sys.executable, "-B", "-c", crasher, str(DRIVERS_DIR), str(gate)], timeout=30)
            self.assertEqual(res.returncode, 137)
            # The kernel released the flock, but durable in_flight state keeps everything closed.
            survivor = ordewell_driver.StageGateGuard(gate)
            for stage in ("task1", "task2"):
                ok, msg = survivor.verify_can_enter_stage(stage)
                self.assertFalse(ok)
                self.assertIn("in flight or crashed", msg)
                self.assertEqual(survivor.begin_stage_execution(stage)[0], False)
            with self.assertRaises(ordewell_driver.StageGateError):
                survivor.authorize_stage(stage="task2", operator_token="t2", base_commit="c0")
            with self.assertRaises(ordewell_driver.StageGateError):
                survivor.accept_review(stage="task1", operator_token="acc", accepted_commit="c1")
            with self.assertRaises(ordewell_driver.StageGateError):
                survivor.authorize_stage(stage="task1", operator_token="t1", base_commit="c0")  # replay
            survivor.authorize_stage(stage="task1", operator_token="t1-recover", base_commit="c0")
            data = json.loads(gate.read_text(encoding="utf-8"))
            self.assertEqual(data["history"][-1]["event"], "recovered_in_flight")
            self.assertTrue(survivor.verify_can_enter_stage("task1")[0])

    def test_multiprocess_race_grants_exactly_one_stage_lease(self) -> None:
        """Real OS processes (not threads) racing begin_stage_execution on one gate file."""
        with tempfile.TemporaryDirectory(prefix="ow-mp-race-") as tmp:
            root = Path(tmp).resolve()
            gate = root / "gate" / "gate.json"
            ordewell_driver.StageGateGuard(gate).authorize_stage(stage="task1", operator_token="t1", base_commit="c0")
            racer = (
                "import sys, time; sys.path.insert(0, sys.argv[1]); import ordewell_driver as d\n"
                "g = d.StageGateGuard(sys.argv[2])\n"
                "while time.time() < float(sys.argv[4]): pass\n"
                "ok, msg, lease = g.begin_stage_execution(sys.argv[3])\n"
                "print('LEASE' if ok else 'REFUSED')\n"
            )
            start_at = str(time.time() + 1.5)
            procs = [
                subprocess.Popen(
                    [sys.executable, "-B", "-c", racer, str(DRIVERS_DIR), str(gate), "task1" if i % 2 == 0 else "task2", start_at],
                    stdout=subprocess.PIPE, text=True,
                )
                for i in range(12)
            ]
            outs = [p.communicate(timeout=60)[0].strip() for p in procs]
            self.assertEqual([p.returncode for p in procs], [0] * 12)
            task1_outs = outs[0::2]
            self.assertEqual(task1_outs.count("LEASE"), 1, outs)
            self.assertEqual(outs[1::2], ["REFUSED"] * 6, outs)

    def test_concurrency_race_stress_never_spawns_task2_while_task1_review_pending(self) -> None:
        """12 barrier-synchronized threads on the in-process mock: driver-level serialization only."""
        with tempfile.TemporaryDirectory(prefix="ow-race-stress-") as tmp:
            fx = _Fixture(tmp)
            fx.sessions["sess"]["complete_after"] = 0.4
            with fx.daemon as daemon:
                fx.authorize()
                boundary = fx.boundary(allow_no_isolation_diff=True)
                n_threads = 12
                barrier = threading.Barrier(n_threads)
                results_t1, results_t2 = [], []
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
                    t.join(timeout=30.0)

                t1_passes = [r for r in results_t1 if r["overall_status"] == "PASS_PENDING_REVIEW"]
                t1_blocks = [r for r in results_t1 if r["overall_status"] == "BLOCKED"]
                self.assertEqual(len(t1_passes), 1, results_t1)
                self.assertEqual(len(t1_blocks), 5, results_t1)
                self.assertTrue(all(r["overall_status"] == "BLOCKED" for r in results_t2), results_t2)
                self.assertEqual(daemon.state["dispatched_tasks"], ["task-1"])

    def test_full_gated_sequence_requires_accept_between_every_stage(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-seq-") as tmp:
            fx = _Fixture(tmp)
            with fx.daemon as daemon:
                b = fx.boundary(allow_no_isolation_diff=True)
                fx.authorize("task1")
                self.assertEqual(b.execute_bounded_stage("task1", goal="1")["overall_status"], "PASS_PENDING_REVIEW")
                self.assertEqual(b.execute_bounded_stage("task2", goal="2")["overall_status"], "BLOCKED")
                with self.assertRaises(ordewell_driver.StageGateError):
                    fx.authorize("task2")
                fx.guard.accept_review(stage="task1", operator_token=fx.token(), accepted_commit=fx.base)
                self.assertEqual(b.execute_bounded_stage("task2", goal="2")["overall_status"], "BLOCKED")
                self.assertEqual(daemon.state["dispatched_tasks"], ["task-1"])
                fx.authorize("task2")
                self.assertEqual(b.execute_bounded_stage("task3", goal="3")["overall_status"], "BLOCKED")
                self.assertEqual(b.execute_bounded_stage("task2", goal="2")["overall_status"], "PASS_PENDING_REVIEW")
                self.assertEqual(daemon.state["dispatched_tasks"], ["task-1", "task-2"])
                self.assertEqual(b.execute_bounded_stage("task3", goal="3")["overall_status"], "BLOCKED")
                # Another plan/session cannot ride on this gate.
                other = fx.boundary("other-session", allow_no_isolation_diff=True)
                fx.sessions["other-session"] = _session()
                self.assertEqual(other.execute_bounded_stage("task2", goal="x")["overall_status"], "BLOCKED")

    # ------------------------------------------------------------------ MEDIUM-2
    def test_real_daemon_probe_never_masks_missing_binary_and_readiness_report(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-missing-daemon-") as tmp:
            missing_main = Path(tmp) / "nonexistent" / "main.js"
            probe = ordewell_driver.probe_real_daemon_contract(
                web_server_main=missing_main,
                core_index_js=Path(tmp) / "nonexistent" / "index.js",
            )
            self.assertEqual(probe["status"], "REAL_DAEMON_NOT_VERIFIED")
            self.assertEqual(probe["gate_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION")
            self.assertEqual(probe["exit_code"], 1)
            self.assertEqual(probe["model_calls"], 0)

            # No explicit artifacts at all -> never auto-discovered, even if a prefix env var points somewhere.
            fake_prefix = Path(tmp) / "fake-prefix"
            (fake_prefix / "node_modules/@ordewell/web/dist/server").mkdir(parents=True)
            (fake_prefix / "node_modules/@ordewell/web/dist/server/main.js").write_text("// not ordewell\n", encoding="utf-8")
            (fake_prefix / "node_modules/@ordewell/core/dist").mkdir(parents=True)
            (fake_prefix / "node_modules/@ordewell/core/dist/index.js").write_text("// not ordewell\n", encoding="utf-8")
            old = {k: os.environ.get(k) for k in ("ORDEWELL_V0131_PREFIX", "ORDEWELL_V0131_WEB_MAIN", "ORDEWELL_V0131_CORE_JS", "ORDEWELL_V0131_BIN")}
            os.environ["ORDEWELL_V0131_PREFIX"] = str(fake_prefix)
            os.environ["ORDEWELL_V0131_WEB_MAIN"] = str(fake_prefix / "node_modules/@ordewell/web/dist/server/main.js")
            os.environ["ORDEWELL_V0131_CORE_JS"] = str(fake_prefix / "node_modules/@ordewell/core/dist/index.js")
            os.environ["ORDEWELL_V0131_BIN"] = "/bin/true"
            try:
                self.assertEqual(ordewell_driver.probe_real_daemon_contract()["status"], "REAL_DAEMON_NOT_VERIFIED")
                # Explicit but un-pinned artifacts are refused by hash before anything is executed.
                wrong = ordewell_driver.probe_real_daemon_contract(
                    web_server_main=fake_prefix / "node_modules/@ordewell/web/dist/server/main.js",
                    core_index_js=fake_prefix / "node_modules/@ordewell/core/dist/index.js",
                )
                self.assertEqual(wrong["status"], "REAL_DAEMON_NOT_VERIFIED")
                self.assertIn("pinned", wrong["reason"])
                rep = readiness_report.build_readiness_report(check_network_tls=False)
            finally:
                for key, value in old.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

        self.assertEqual(rep["model_calls"], 0)
        self.assertEqual(rep["ordewell_gate_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION")
        self.assertIn("ordewell_daemon_side_enforcement", rep["ordewell_gate_unmet"])
        self.assertEqual(rep["real_daemon_status"], "REAL_DAEMON_NOT_VERIFIED")
        self.assertEqual(rep["live_prerequisites_status"], "BLOCKED")
        self.assertEqual(rep["overall_verdict"], "BLOCKED")
        by_id = {c["id"]: c for c in rep["checks"]}
        self.assertEqual(by_id["v2_manifest_hashes"]["status"], "READY")
        self.assertEqual(by_id["allowlist_proxy_unix_connect"]["status"], "READY")
        self.assertEqual(by_id["bwrap_and_timeout_pg_cleanup"]["status"], "READY")
        self.assertEqual(by_id["ordewell_gate_contract"]["status"], "READY")
        self.assertEqual(by_id["ordewell_gate_contract"]["category"], "ordewell_gate")
        self.assertEqual(by_id["ordewell_real_daemon_smoke"]["status"], "NOT_VERIFIED")
        self.assertEqual(by_id["ordewell_ai_runner_scope"]["status"], "NOT_VERIFIED")
        self.assertEqual(by_id["ordewell_daemon_side_enforcement"]["status"], "BLOCKED")
        self.assertEqual(by_id["egress_tls_handshake"]["status"], "NOT_VERIFIED")
        self.assertEqual(by_id["isolated_auth_files"]["status"], "BLOCKED")
        self.assertIn("isolated_auth_files", rep["live_infrastructure_blockers"])
        self.assertIn("live_egress_sockets", rep["live_infrastructure_blockers"])
        self.assertNotIn("ORDEWELL_GATE_VERIFIED", json.dumps(rep))
        self.assertNotIn("LIVE_PREREQUISITES_READY", json.dumps(rep))

    def test_readiness_report_cli_exits_nonzero_when_blocked(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ORDEWELL_", "VIRTUOSO_BENCHMARK_"))}
        res = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "readiness_report.py")],
            capture_output=True, text=True, timeout=120, env=env,
        )
        self.assertNotEqual(res.returncode, 0, res.stdout[-400:])
        rep = json.loads(res.stdout)
        self.assertEqual(rep["overall_verdict"], "BLOCKED")
        self.assertEqual(rep["ordewell_gate_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION")
        self.assertEqual(rep["real_daemon_status"], "REAL_DAEMON_NOT_VERIFIED")

    def test_env_contract_and_safe_settings_are_conservative(self) -> None:
        env = ordewell_driver.ordewell_env_contract()
        self.assertEqual(env["ORDEWELL_AUTONOMOUS_MODE"], "false")
        self.assertEqual(env["ORDEWELL_APPROVAL_MODE"], "deny")
        self.assertEqual(
            ordewell_driver.SAFE_RUN_SETTINGS,
            {"supervisorLevel": "off", "autorun": False, "mergeAtGatesAutomatically": False, "delegationTokens": 0},
        )
        self.assertEqual(ordewell_driver.evaluate_effective_settings(SAFE_SETTINGS), [])
        self.assertTrue(ordewell_driver.evaluate_effective_settings({}))
        self.assertTrue(ordewell_driver.evaluate_effective_settings(None))
        self.assertTrue(ordewell_driver.evaluate_effective_settings({"autonomousMode": None, "run": SAFE_SETTINGS["run"]}))


if __name__ == "__main__":
    unittest.main()
