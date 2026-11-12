"""Model-free tests against a REAL @ordewell/web@0.13.1 daemon process (no mock, no model call).

These tests start the pinned, hash-verified daemon in an isolated HOME with conservative settings
and drive it through ``OrdewellOrchestrationBoundary`` using ``type: script`` tasks only. They are
the real-process evidence for PR #17 findings HIGH-1/2/3 and MEDIUM-1.

Explicit configuration (nothing is auto-discovered):
  ORDEWELL_REAL_WEB_MAIN   path to node_modules/@ordewell/web/dist/server/main.js   (0.13.1)
  ORDEWELL_REAL_CORE_JS    path to node_modules/@ordewell/core/dist/index.js        (0.13.1)
  ORDEWELL_REAL_GIT_BIN    optional git >= 2.38 used for the worktree-isolation tests
  ORDEWELL_REAL_DAEMON_REQUIRED=1   fail (instead of skip) when the artifacts are missing — set in CI

Scope that stays NOT verified here: type:ai tasks, StructuredRunner / codex app-server / MCP
task_complete, an AI change task landing through Ordewell's merge gate, supervisor wake-up turns.
"""

from __future__ import annotations

import http.client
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


REPO_ROOT = Path(__file__).resolve().parent.parent
BENCHMARK_ROOT = REPO_ROOT / "benchmarks" / "virtuoso-vs-ordewell"
STARTER_DIR = BENCHMARK_ROOT / "starter" / "stock-reserve-service"
DRIVERS_DIR = BENCHMARK_ROOT / "drivers"

if str(DRIVERS_DIR) not in sys.path:
    sys.path.insert(0, str(DRIVERS_DIR))

import ordewell_driver  # noqa: E402
import readiness_report  # noqa: E402


WEB_MAIN = os.environ.get("ORDEWELL_REAL_WEB_MAIN", "").strip()
CORE_JS = os.environ.get("ORDEWELL_REAL_CORE_JS", "").strip()
GIT_BIN = os.environ.get("ORDEWELL_REAL_GIT_BIN", "").strip() or None
REQUIRED = os.environ.get("ORDEWELL_REAL_DAEMON_REQUIRED", "").strip() == "1"
SESSION = "sess-real-01"


def _artifact_problem() -> str | None:
    if not WEB_MAIN or not CORE_JS:
        return "ORDEWELL_REAL_WEB_MAIN / ORDEWELL_REAL_CORE_JS are not set (real daemon artifacts must be explicit)"
    check = ordewell_driver.verify_pinned_ordewell_artifacts(Path(WEB_MAIN), Path(CORE_JS))
    if not check["ok"]:
        return "pinned @ordewell 0.13.1 artifact check failed: " + "; ".join(check["problems"])
    if not shutil.which("node"):
        return "node executable not found"
    return None


def _git_version(git_exe: str) -> tuple:
    out = subprocess.run([git_exe, "--version"], capture_output=True, text=True, timeout=10).stdout
    parsed = ordewell_driver.parse_git_version(out)
    return (parsed[0], parsed[1]) if parsed else (0, 0)


class _RealEnv:
    """One isolated real daemon + starter git workspace + bound stage gate."""

    def __init__(
        self,
        scripts: list,
        *,
        read_only: tuple = (),
        isolation: bool = False,
        git_bin: str | None = None,
        **daemon_kwargs,
    ) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ow-real-")
        self.root = Path(self._tmp.name).resolve()
        self.ws = self.root / "ws"
        self.git = git_bin or shutil.which("git") or "git"
        shutil.copytree(STARTER_DIR, self.ws, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.git_env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        self.g("init", "-b", "master")
        self.g("config", "user.email", "bench@virtuoso.local")
        self.g("config", "user.name", "Bench Test")
        self.g("add", ".")
        self.g("commit", "-m", "Starter baseline")
        self.base = self.g("rev-parse", "HEAD")
        self.daemon = ordewell_driver.IsolatedOrdewellDaemon(
            web_server_main=Path(WEB_MAIN),
            core_index_js=Path(CORE_JS),
            root=self.root,
            workspace=self.ws,
            git_bin=git_bin,
            worktree_isolation=isolation,
            **daemon_kwargs,
        )
        self.daemon.seed_session(ordewell_driver.script_plan_tasks(scripts, read_only=read_only), session_id=SESSION)
        self.guard = ordewell_driver.StageGateGuard(self.root / "gate" / "stage_gate.json")
        self._tok = 0
        self.isolation = isolation

    def g(self, *args: str, env: dict | None = None, stdin: str | None = None) -> str:
        res = subprocess.run(
            [self.git, *args], cwd=self.ws, check=True, capture_output=True, text=True,
            env=env or self.git_env, input=stdin,
        )
        return res.stdout.strip()

    def token(self) -> str:
        self._tok += 1
        return f"real-op-token-{self._tok}-{os.urandom(4).hex()}"

    def authorize(self, stage: str, base: str | None = None) -> None:
        self.guard.authorize_stage(
            stage=stage, operator_token=self.token(), base_commit=base or self.base,
            workspace=self.ws, session_id=SESSION,
        )

    def boundary(self, **kwargs) -> ordewell_driver.OrdewellOrchestrationBoundary:
        params = dict(
            workspace=self.ws,
            guard=self.guard,
            daemon_url=self.daemon.base_url,
            session_id=SESSION,
            token_file=self.daemon.token_file,
            skip_generate_when_loaded=True,
            allow_no_isolation_diff=not self.isolation,
            git_bin=self.git,
            timeout_seconds=30.0,
            poll_interval_seconds=0.1,
            liveness_probe_seconds=5.0,
            execution_mode="real_daemon_script",
        )
        params.update(kwargs)
        return ordewell_driver.OrdewellOrchestrationBoundary(**params)

    def raw(self, method: str, path: str, body: dict | None = None) -> tuple:
        """Direct token-holding HTTP client that bypasses the driver allowlist on purpose."""
        conn = http.client.HTTPConnection("127.0.0.1", self.daemon.port, timeout=15)
        headers = {"Authorization": "Bearer " + self.daemon.token_file.read_text(encoding="utf-8").strip()}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8", errors="replace")
        finally:
            conn.close()

    def session(self) -> dict:
        return self.daemon.client().get_session(SESSION, workspace=str(self.ws))

    def statuses(self) -> dict:
        return {t["id"]: t["status"] for t in self.session()["run"]["tasks"]}

    def __enter__(self) -> "_RealEnv":
        self.daemon.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.daemon.stop()
        self._tmp.cleanup()


class RealOrdewellDaemonGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        problem = _artifact_problem()
        if problem:
            if REQUIRED:
                raise AssertionError(f"ORDEWELL_REAL_DAEMON_REQUIRED=1 but real daemon is unavailable: {problem}")
            raise unittest.SkipTest(f"REAL DAEMON NOT_VERIFIED (skipped, not passed): {problem}")

    # ------------------------------------------------------------------ baseline smoke
    def test_real_daemon_script_smoke_and_readiness_scope(self) -> None:
        probe = ordewell_driver.probe_real_daemon_contract(
            web_server_main=Path(WEB_MAIN), core_index_js=Path(CORE_JS), git_bin=GIT_BIN
        )
        failed = [c for c in probe.get("checks", []) if c["status"] != "PASS"]
        self.assertEqual(probe["status"], "REAL_DAEMON_SCRIPT_SMOKE_VERIFIED", (probe.get("reason"), failed))
        self.assertEqual(probe["model_calls"], 0)
        # A passing script/HTTP smoke never upgrades the gate.
        self.assertEqual(probe["gate_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION")
        self.assertIn("ai_tasks_structured_runner", probe["not_verified_scope"])
        self.assertEqual(probe["artifacts"]["core_index_js"]["sha256"], ordewell_driver.PINNED_CORE_INDEX_SHA256)
        self.assertEqual(probe["artifacts"]["web_server_main"]["sha256"], ordewell_driver.PINNED_WEB_MAIN_SHA256)

        rep = readiness_report.build_readiness_report(
            web_server_main=Path(WEB_MAIN), core_index_js=Path(CORE_JS), git_bin=GIT_BIN
        )
        by_id = {c["id"]: c for c in rep["checks"]}
        self.assertEqual(rep["real_daemon_status"], "REAL_DAEMON_SCRIPT_SMOKE_VERIFIED")
        self.assertEqual(by_id["ordewell_real_daemon_smoke"]["status"], "READY")
        self.assertEqual(rep["ordewell_gate_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION")
        self.assertEqual(rep["overall_verdict"], "BLOCKED")
        self.assertEqual(rep["model_calls"], 0)

    # ------------------------------------------------------------------ HIGH-1
    def test_long_running_script_is_polled_to_terminal_before_review_pending(self) -> None:
        delay = 4
        with tempfile.TemporaryDirectory(prefix="ow-real-m-") as mtmp:
            m1, m2 = Path(mtmp) / "m1", Path(mtmp) / "m2"
            with _RealEnv([f"sleep {delay} && echo done >> {m1}", f"echo two >> {m2}"]) as env:
                env.authorize("task1")
                boundary = env.boundary()
                seen: dict = {}

                def _observe() -> None:
                    # Mid-flight: the daemon acknowledged the spawn long ago, the work is NOT done.
                    seen["status"] = env.statuses().get("task-1")
                    seen["marker_mid"] = m1.exists()
                    seen["gate_mid"] = json.loads(env.guard.gate_file.read_text(encoding="utf-8"))

                observer = threading.Timer(delay / 2.0, _observe)
                observer.start()
                t0 = time.monotonic()
                res = boundary.execute_bounded_stage("task1", goal="Stage 1")
                elapsed = time.monotonic() - t0
                observer.join(timeout=10)
                self.assertEqual(res["overall_status"], "PASS_PENDING_REVIEW", res)
                self.assertGreaterEqual(elapsed, delay)
                self.assertEqual(seen["status"], "in_progress")
                self.assertFalse(seen["marker_mid"])
                self.assertEqual(seen["gate_mid"]["in_flight"]["stage"], "task1")
                self.assertIsNone(seen["gate_mid"]["pending_review"])
                self.assertEqual(m1.read_text(encoding="utf-8").splitlines(), ["done"])
                self.assertIn("terminal_state_confirmed", [t["to"] for t in res["stage_transitions"]])
                self.assertEqual(res["metric"]["model_calls"], 0)
                self.assertFalse(m2.exists())

    def test_failed_script_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-real-m-") as mtmp:
            m2 = Path(mtmp) / "m2"
            with _RealEnv(["sleep 1; echo boom >&2; exit 3", f"echo two >> {m2}"]) as env:
                env.authorize("task1")
                res = env.boundary().execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(res["overall_status"], "BLOCKED", res)
                self.assertEqual(res["task_status"], "failed")
                self.assertEqual(res["background_state"], "not_running:failed")
                self.assertTrue(res["command_dispatched"])
                data = json.loads(env.guard.gate_file.read_text(encoding="utf-8"))
                self.assertIsNone(data["pending_review"])
                self.assertEqual(data["last_failure"]["stage"], "task1")
                # Nothing is review-pending, so nothing can be ACCEPTed and Task 2 cannot be authorized.
                with self.assertRaises(ordewell_driver.StageGateError):
                    env.guard.accept_review(stage="task1", operator_token=env.token(), accepted_commit=env.base)
                with self.assertRaises(ordewell_driver.StageGateError):
                    env.authorize("task2")
                self.assertEqual(env.boundary().execute_bounded_stage("task1", goal="again")["overall_status"], "BLOCKED")
                time.sleep(1.0)
                self.assertFalse(m2.exists())
                self.assertEqual(env.statuses()["task-2"], "pending")

    def test_timeout_stops_the_real_process_and_reports_liveness(self) -> None:
        unique = f"61.{os.getpid() % 10000:04d}7"
        with tempfile.TemporaryDirectory(prefix="ow-real-m-") as mtmp:
            m1 = Path(mtmp) / "m1"
            with _RealEnv([f"sleep {unique} && echo late >> {m1}", "echo two"]) as env:
                env.authorize("task1")
                t0 = time.monotonic()
                res = env.boundary(timeout_seconds=3.0).execute_bounded_stage("task1", goal="Stage 1")
                elapsed = time.monotonic() - t0
                self.assertEqual(res["overall_status"], "BLOCKED", res)
                self.assertTrue(res["timed_out"])
                self.assertEqual(res["task_status"], "in_progress")
                self.assertTrue(res["stop_issued"])
                self.assertGreaterEqual(elapsed, 3.0)
                self.assertLess(elapsed, 20.0)
                # The daemon puts a stopped task back to "pending": proven not running, never a success.
                self.assertEqual(res["background_state"], "not_running:pending")
                time.sleep(0.5)
                alive = subprocess.run(["pgrep", "-f", f"sleep {unique}"], capture_output=True, text=True).stdout.split()
                self.assertEqual(alive, [], "timed-out script process survived the stop")
                self.assertFalse(m1.exists())
                self.assertFalse(env.guard.verify_can_enter_stage("task1")[0])
                self.assertIsNone(json.loads(env.guard.gate_file.read_text(encoding="utf-8"))["pending_review"])

    def test_post_spawn_disconnect_is_blocked_with_unknown_background_state(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-real-m-") as mtmp:
            m1 = Path(mtmp) / "m1"
            with _RealEnv([f"sleep 6 && echo late >> {m1}", "echo two"]) as env:
                env.authorize("task1")
                killer = threading.Timer(1.5, env.daemon.kill)
                killer.start()
                res = env.boundary(timeout_seconds=20.0).execute_bounded_stage("task1", goal="Stage 1")
                killer.join(timeout=10)
                self.assertEqual(res["overall_status"], "BLOCKED", res)
                self.assertTrue(res["command_dispatched"])
                self.assertFalse(res["stop_issued"])
                self.assertIn("stop_error", res)
                # The driver must not claim the work stopped (or finished) when it cannot know.
                self.assertEqual(res["background_state"], "unknown_daemon_unreachable")
                data = json.loads(env.guard.gate_file.read_text(encoding="utf-8"))
                self.assertIsNone(data["pending_review"])
                self.assertIsNone(data["authorized"])
                self.assertFalse(env.guard.verify_can_enter_stage("task1")[0])
                self.assertFalse(env.guard.verify_can_enter_stage("task2")[0])

    # ------------------------------------------------------------------ HIGH-2
    def test_task2_never_starts_without_accept_then_starts_exactly_once(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-real-m-") as mtmp:
            m1, m2, m3 = (Path(mtmp) / n for n in ("m1", "m2", "m3"))
            scripts = [f"sleep 1 && echo ran >> {m1}", f"echo ran >> {m2}", f"echo ran >> {m3}"]
            with _RealEnv(scripts) as env:
                self.assertEqual(env.daemon.reachable_agent_clis(), [])
                self.assertEqual(
                    ordewell_driver.evaluate_effective_settings(
                        env.daemon.client().get_settings(session_id=SESSION, workspace=str(env.ws))
                    ),
                    [],
                )
                boundary = env.boundary()
                env.authorize("task1")
                r1 = boundary.execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(r1["overall_status"], "PASS_PENDING_REVIEW", r1)

                # Task 1 terminal -> review pending -> give the daemon time to auto-advance if it would.
                time.sleep(3.0)
                sess = env.session()
                self.assertEqual({t["id"]: t["status"] for t in sess["run"]["tasks"]},
                                 {"task-1": "completed", "task-2": "pending", "task-3": "pending"})
                self.assertFalse(any(sess["run"]["activity"].values()), sess["run"]["activity"])
                self.assertEqual(sess["run"]["runSettings"]["supervisorLevel"], "off")
                self.assertFalse(m2.exists(), "Task 2 spawned without operator ACCEPT")  # spawn count 0

                r2_early = boundary.execute_bounded_stage("task2", goal="Stage 2")
                self.assertEqual(r2_early["overall_status"], "BLOCKED")
                self.assertFalse(r2_early["command_dispatched"])
                with self.assertRaises(ordewell_driver.StageGateError):
                    env.authorize("task2")  # not ACCEPTed yet
                self.assertFalse(m2.exists())

                env.guard.accept_review(stage="task1", operator_token=env.token(), accepted_commit=env.base,
                                        workspace=env.ws, session_id=SESSION)
                env.authorize("task2")
                r2 = boundary.execute_bounded_stage("task2", goal="Stage 2")
                self.assertEqual(r2["overall_status"], "PASS_PENDING_REVIEW", r2)
                time.sleep(2.0)
                self.assertEqual(len(m1.read_text(encoding="utf-8").splitlines()), 1)
                self.assertEqual(len(m2.read_text(encoding="utf-8").splitlines()), 1)  # exactly one Task 2 start
                self.assertFalse(m3.exists())
                self.assertEqual(env.statuses(), {"task-1": "completed", "task-2": "completed", "task-3": "pending"})
                self.assertEqual(boundary.execute_bounded_stage("task3", goal="Stage 3")["overall_status"], "BLOCKED")
                self.assertEqual(boundary.execute_bounded_stage("task2", goal="again")["overall_status"], "BLOCKED")
                self.assertEqual(len(m2.read_text(encoding="utf-8").splitlines()), 1)

    def test_adversarial_daemon_settings_are_refused_before_dispatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-real-m-") as mtmp:
            m1 = Path(mtmp) / "m1"
            with _RealEnv([f"echo ran >> {m1}", "echo two"]) as env:
                env.authorize("task1")
                boundary = env.boundary()
                attacks = {
                    "supervisor_act": {"run": {"supervisorLevel": "act"}},
                    "supervisor_watch": {"run": {"supervisorLevel": "watch"}},
                    "autorun": {"run": {"autorun": True}},
                    "merge_at_gates": {"run": {"mergeAtGatesAutomatically": True}},
                }
                applied = []
                for name, body in attacks.items():
                    # A direct API/UI client flips the setting on the open session.
                    status, text = env.raw("PATCH", "/api/settings", {**body, "sessionId": SESSION})
                    self.assertEqual(status, 200, (name, text[:200]))
                    applied.append(name)
                    res = boundary.execute_bounded_stage("task1", goal="Stage 1")
                    self.assertEqual(res["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION", (name, res))
                    self.assertFalse(res["command_dispatched"], name)
                    self.assertIn("settings:", res["reason"])
                    env.daemon.client().enforce_safe_run_settings(session_id=SESSION)
                self.assertEqual(len(applied), len(attacks))
                self.assertFalse(m1.exists(), "a task was dispatched under unsafe settings")
                self.assertEqual(env.statuses()["task-1"], "pending")
                # Back on conservative settings the same (unconsumed) authorization works.
                self.assertEqual(boundary.execute_bounded_stage("task1", goal="Stage 1")["overall_status"], "PASS_PENDING_REVIEW")

            # Daemon launched in Full autonomy through the environment: no PATCH can lower it, so refuse.
            m1b = Path(mtmp) / "m1b"
            with _RealEnv([f"echo ran >> {m1b}", "echo two"],
                          adversarial_env={"ORDEWELL_AUTONOMOUS_MODE": "true", "ORDEWELL_APPROVAL_MODE": "allow"}) as env:
                settings = env.daemon.client().get_settings(session_id=SESSION, workspace=str(env.ws))
                self.assertIs(settings["autonomousMode"], True)
                env.authorize("task1")
                res = env.boundary().execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(res["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION", res)
                self.assertIn("autonomousMode", res["reason"])
                self.assertFalse(res["command_dispatched"])
                self.assertFalse(m1b.exists())

            # Unsafe settings pre-seeded on disk and not corrected by the launcher.
            m1c = Path(mtmp) / "m1c"
            with _RealEnv([f"echo ran >> {m1c}", "echo two"],
                          adversarial_settings={"supervisorLevel": "act", "autorun": True, "mergeAtGatesAutomatically": True},
                          enforce_safe_settings=False) as env:
                env.authorize("task1")
                res = env.boundary().execute_bounded_stage("task1", goal="Stage 1")
                self.assertEqual(res["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION", res)
                for key in ("supervisorLevel", "autorun", "mergeAtGatesAutomatically"):
                    self.assertIn(key, res["reason"])
                self.assertFalse(m1c.exists())

    def test_isolated_home_and_private_token_keep_host_state_untouched(self) -> None:
        host_dir = Path.home() / ".ordewell"
        before = sorted(p.name for p in host_dir.iterdir()) if host_dir.is_dir() else None
        with _RealEnv(["echo one", "echo two"]) as env:
            token_file = env.daemon.token_file
            self.assertTrue(str(token_file).startswith(str(env.root)))
            self.assertEqual(token_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(token_file.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(env.daemon.env["HOME"], str(env.daemon.home_dir))
            self.assertEqual(env.daemon.env["ORDEWELL_SETTINGS_PATH"], str(env.daemon.settings_path))
            self.assertEqual(env.daemon.env["ORDEWELL_AUTONOMOUS_MODE"], "false")
            self.assertEqual(env.daemon.env["ORDEWELL_APPROVAL_MODE"], "deny")
            self.assertNotIn(str(Path.home() / ".nvm"), env.daemon.env["PATH"])
            self.assertEqual(env.raw("GET", "/api/server")[0], 200)
            unauth = http.client.HTTPConnection("127.0.0.1", env.daemon.port, timeout=10)
            unauth.request("GET", "/api/server")
            self.assertEqual(unauth.getresponse().status, 401)
            unauth.close()
        after = sorted(p.name for p in host_dir.iterdir()) if host_dir.is_dir() else None
        self.assertEqual(before, after, "host ~/.ordewell was modified by an isolated daemon run")

    def test_python_gate_does_not_stop_a_direct_token_holding_client(self) -> None:
        """Documents the residual risk: the gate is driver-side; the daemon itself enforces nothing."""
        with tempfile.TemporaryDirectory(prefix="ow-real-m-") as mtmp:
            m1, m2 = Path(mtmp) / "m1", Path(mtmp) / "m2"
            with _RealEnv([f"echo ran >> {m1}", f"echo ran >> {m2}", "echo three"]) as env:
                env.authorize("task1")
                self.assertEqual(env.boundary().execute_bounded_stage("task1", goal="1")["overall_status"], "PASS_PENDING_REVIEW")
                self.assertFalse(env.guard.verify_can_enter_stage("task2")[0])  # Python gate: review pending
                # ...but any client that can read the bearer token starts Task 2 anyway.
                status, text = env.raw("POST", f"/api/plans/{SESSION}/execute-command", {"command": "run_task", "task": "task-2"})
                self.assertEqual(status, 200, text[:200])
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and not m2.exists():
                    time.sleep(0.1)
                self.assertTrue(m2.exists(), "expected the documented direct-daemon bypass to start Task 2")
                # Therefore no report in this repository may claim a verified gate.
                probe_status = ordewell_driver.probe_real_daemon_contract()  # no artifacts -> not verified
                self.assertEqual(probe_status["gate_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION")
                self.assertIn("BLOCKED", ordewell_driver.REAL_DAEMON_NOT_VERIFIED_SCOPE["daemon_side_enforcement"])

    # ------------------------------------------------------------------ real process / daemon races
    def test_real_process_race_spawns_task1_once_and_task2_never(self) -> None:
        racer = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import ordewell_driver as d
import time
from pathlib import Path
cfg = json.loads(sys.argv[2])
guard = d.StageGateGuard(Path(cfg["gate"]))
boundary = d.OrdewellOrchestrationBoundary(
    workspace=Path(cfg["ws"]), guard=guard, daemon_url=cfg["url"], session_id=cfg["session"],
    token_file=Path(cfg["token_file"]), skip_generate_when_loaded=True, allow_no_isolation_diff=True,
    timeout_seconds=30.0, poll_interval_seconds=0.1, execution_mode="real_daemon_script",
)
while time.time() < cfg["start_at"]:
    pass
res = boundary.execute_bounded_stage(cfg["stage"], goal="race")
print(json.dumps({"stage": cfg["stage"], "status": res["overall_status"], "dispatched": res.get("command_dispatched")}))
"""
        with tempfile.TemporaryDirectory(prefix="ow-real-m-") as mtmp:
            m1, m2 = Path(mtmp) / "m1", Path(mtmp) / "m2"
            with _RealEnv([f"sleep 1 && echo ran >> {m1}", f"echo ran >> {m2}", "echo three"]) as env:
                env.authorize("task1")
                start_at = time.time() + 2.5
                procs = []
                for i in range(10):
                    cfg = {
                        "gate": str(env.guard.gate_file), "ws": str(env.ws), "url": env.daemon.base_url,
                        "session": SESSION, "token_file": str(env.daemon.token_file),
                        "stage": "task1" if i % 2 == 0 else "task2", "start_at": start_at,
                    }
                    procs.append(subprocess.Popen(
                        [sys.executable, "-B", "-c", racer, str(DRIVERS_DIR), json.dumps(cfg)],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    ))
                outs = []
                for p in procs:
                    out, err = p.communicate(timeout=120)
                    self.assertEqual(p.returncode, 0, err[-800:])
                    outs.append(json.loads(out.strip().splitlines()[-1]))
                t1 = [o for o in outs if o["stage"] == "task1"]
                t2 = [o for o in outs if o["stage"] == "task2"]
                self.assertEqual(sorted(o["status"] for o in t1), ["BLOCKED"] * 4 + ["PASS_PENDING_REVIEW"], outs)
                self.assertEqual([o["status"] for o in t2], ["BLOCKED"] * 5, outs)
                self.assertEqual(sum(1 for o in outs if o["dispatched"]), 1, outs)
                time.sleep(2.0)
                self.assertEqual(len(m1.read_text(encoding="utf-8").splitlines()), 1)  # exactly one real spawn
                self.assertFalse(m2.exists())
                self.assertEqual(env.statuses(), {"task-1": "completed", "task-2": "pending", "task-3": "pending"})

    def test_real_daemon_refuses_concurrent_duplicate_and_dependent_starts(self) -> None:
        """Daemon-level atomicity (direct HTTP, no Python gate): 1 start of task-1, 0 of task-2."""
        with tempfile.TemporaryDirectory(prefix="ow-real-m-") as mtmp:
            m1, m2 = Path(mtmp) / "m1", Path(mtmp) / "m2"
            with _RealEnv([f"sleep 2 && echo ran >> {m1}", f"echo ran >> {m2}"]) as env:
                env.daemon.client().load_session(SESSION, workspace=str(env.ws))
                results: list = []
                lock = threading.Lock()
                barrier = threading.Barrier(16)

                def _fire(task: str) -> None:
                    barrier.wait(timeout=10)
                    status, _text = env.raw("POST", f"/api/plans/{SESSION}/execute-command", {"command": "run_task", "task": task})
                    with lock:
                        results.append((task, status))

                threads = [threading.Thread(target=_fire, args=("task-1" if i % 2 == 0 else "task-2",)) for i in range(16)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=30)
                self.assertEqual(sorted(s for t, s in results if t == "task-1"), [200] + [400] * 7, results)
                self.assertEqual([s for t, s in results if t == "task-2"], [400] * 8, results)
                time.sleep(3.5)
                self.assertEqual(len(m1.read_text(encoding="utf-8").splitlines()), 1)
                self.assertFalse(m2.exists())
                self.assertEqual(env.statuses(), {"task-1": "completed", "task-2": "pending"})


class RealOrdewellWorktreeIsolationTests(unittest.TestCase):
    """Real isolated worktree run (needs git >= 2.38, taken from ORDEWELL_REAL_GIT_BIN or the host)."""

    git_bin: str = ""

    @classmethod
    def setUpClass(cls) -> None:
        problem = _artifact_problem()
        candidate = GIT_BIN or shutil.which("git") or ""
        if not problem and (not candidate or _git_version(candidate) < ordewell_driver.MINIMUM_GIT_VERSION):
            problem = (
                f"git >= 2.38 required for worktree isolation tests (found {_git_version(candidate) if candidate else None}); "
                "set ORDEWELL_REAL_GIT_BIN to an isolated binary"
            )
        if problem:
            if REQUIRED:
                raise AssertionError(f"ORDEWELL_REAL_DAEMON_REQUIRED=1 but worktree tests cannot run: {problem}")
            raise unittest.SkipTest(f"REAL WORKTREE NOT_VERIFIED (skipped, not passed): {problem}")
        cls.git_bin = candidate

    def _land(self, env: _RealEnv, branch: str, base: str, files: dict) -> str:
        """Synthetic landed work: commit onto the daemon-minted integration branch with plumbing only."""
        with tempfile.TemporaryDirectory(prefix="idx-") as tmp:
            ienv = {**env.git_env, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
            env.g("read-tree", base, env=ienv)
            for path, content in files.items():
                blob = env.g("hash-object", "-w", "--stdin", stdin=content)
                env.g("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=ienv)
            tree = env.g("write-tree", env=ienv)
        commit = env.g("commit-tree", tree, "-p", base, "-m", "synthetic landed work")
        env.g("update-ref", f"refs/heads/{branch}", commit)
        return commit

    def _run_isolated(self, files: dict | None, *, dirty_root: bool = False) -> tuple:
        """Run task-1 as a read-only script in a real Ordewell worktree; optionally land work mid-run."""
        if True:
            # A read-only script runs sealed: only its own throwaway worktree is writable, so it reports
            # where it ran on stdout (captured in the task handoff) instead of writing a marker file.
            script = "pwd && git rev-parse --abbrev-ref HEAD && echo scratch > scratch.txt && sleep 4"
            with _RealEnv([script, "echo two"], read_only=(True,), isolation=True, git_bin=self.git_bin) as env:
                env.authorize("task1")
                landed: dict = {}

                def _land_mid_run() -> None:
                    # The daemon mints refs/heads/ordewell/<run>/integration when the run starts; the
                    # session payload only lists it once the run settles, so read it from git.
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        refs = env.g("for-each-ref", "--format=%(refname:short)", "refs/heads/ordewell/").splitlines()
                        branches = [r for r in refs if r.endswith("/integration")]
                        if branches:
                            landed["repo"] = {"integrationBranch": branches[0], "baseRef": env.base}
                            if files:
                                landed["commit"] = self._land(env, branches[0], env.base, files)
                            if dirty_root:
                                (env.ws / "README.md").write_text("root edited during an isolated run\n", encoding="utf-8")
                            return
                        time.sleep(0.1)

                lander = threading.Timer(1.0, _land_mid_run)
                lander.start()
                res = env.boundary().execute_bounded_stage("task1", goal="Stage 1")
                lander.join(timeout=10)
                task1 = env.session()["run"]["tasks"][0]
                info = {
                    "where": str((task1.get("handoff") or {}).get("summary") or "").splitlines(),
                    "landed": landed,
                    "root_status": env.g("status", "--porcelain", "--untracked-files=all"),
                    "root_head": env.g("rev-parse", "HEAD"),
                    "base": env.base,
                    "scratch_in_root": (env.ws / "scratch.txt").exists(),
                    "gate": json.loads(env.guard.gate_file.read_text(encoding="utf-8")),
                    "daemon_diff": env.daemon.client().review_run_diff(SESSION, workspace=str(env.ws)).get("diff"),
                }
                return res, info

    def test_real_worktree_run_passes_on_integration_diff_with_clean_root(self) -> None:
        res, info = self._run_isolated({"stock_reserve/models.py": "# landed on integration\n", "tests/test_models.py": "# t\n"})
        self.assertEqual(res["overall_status"], "PASS_PENDING_REVIEW", res)
        # The script really ran inside an Ordewell-created worktree on an Ordewell task branch.
        self.assertTrue(any("/.ordewell/worktrees/" in line for line in info["where"]), info["where"])
        self.assertTrue(any(line.startswith("ordewell/") for line in info["where"]), info["where"])
        repo = info["landed"]["repo"]
        self.assertEqual(res["isolation"], "isolated_worktree")
        self.assertEqual(res["evidence"]["integration_branch"], repo["integrationBranch"])
        self.assertEqual(res["evidence"]["base_ref"], info["base"])
        self.assertEqual(res["evidence"]["integration_tip"], info["landed"]["commit"])
        self.assertEqual(res["changed_files"], ["stock_reserve/models.py", "tests/test_models.py"])
        self.assertIn("diff --git a/stock_reserve/models.py b/stock_reserve/models.py", info["daemon_diff"])
        # HIGH-3: the root checkout is clean and unmoved, and that did NOT reject the valid diff.
        self.assertEqual([l for l in info["root_status"].splitlines() if ".ordewell/" not in l], [])
        self.assertEqual(info["root_head"], info["base"])
        self.assertFalse(res["auto_merged"])
        self.assertEqual(info["gate"]["pending_review"]["evidence"]["isolation"], "isolated_worktree")

    def test_real_worktree_run_with_nothing_landed_reports_empty_diff(self) -> None:
        res, info = self._run_isolated(None)
        self.assertEqual(res["overall_status"], "PASS_PENDING_REVIEW", res)
        self.assertEqual(res["changed_files"], [])
        self.assertEqual(info["daemon_diff"], "")
        # The read-only script's scratch file stayed in its throwaway worktree.
        self.assertFalse(info["scratch_in_root"])

    def test_real_worktree_negative_controls_fail_closed(self) -> None:
        res, info = self._run_isolated({"stock_reserve/server.py": "# out of scope for task1\n"})
        self.assertEqual(res["overall_status"], "BLOCKED", res)
        self.assertEqual(res["violations"], ["stock_reserve/server.py"])
        self.assertIsNone(info["gate"]["pending_review"])

        res, info = self._run_isolated({"stock_reserve/models.py": "# ok\n"}, dirty_root=True)
        self.assertEqual(res["overall_status"], "BLOCKED", res)
        self.assertIn("ROOT_WORKTREE_DIRTY", res["reason"])
        self.assertEqual(res["root_dirty"], ["README.md"])
        self.assertIsNone(info["gate"]["pending_review"])


if __name__ == "__main__":
    unittest.main()
