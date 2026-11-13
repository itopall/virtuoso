"""Daemon-side review hold POC for @ordewell/core 0.13.1: patch tool + REAL daemon attacks (model-free).

The patched artifact is built by ``drivers/review_hold/review_hold_patch.py`` into a temporary copy
of the lockfile-installed tree (never in place). Every daemon here runs only ``type: script`` tasks;
agent CLI names resolve to fail-closed stubs, so no model can be called.

Threat model exercised: a malicious daemon child that KNOWS the daemon bearer token (the token file
is deliberately left on disk for it) and runs as the same UID. The operator key exists only in this
test process's memory; the daemon only ever sees the public key.

Configuration (same as test_benchmark_ordewell_real_daemon): ORDEWELL_REAL_WEB_MAIN,
ORDEWELL_REAL_CORE_JS (pristine pinned 0.13.1), ORDEWELL_REAL_DAEMON_REQUIRED=1 to fail instead of skip.
"""

from __future__ import annotations

import base64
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
HOLD_DIR = DRIVERS_DIR / "review_hold"
for _p in (DRIVERS_DIR, HOLD_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import ordewell_driver  # noqa: E402
import review_hold_operator as operator  # noqa: E402
import review_hold_patch as patch_tool  # noqa: E402


WEB_MAIN = os.environ.get("ORDEWELL_REAL_WEB_MAIN", "").strip()
CORE_JS = os.environ.get("ORDEWELL_REAL_CORE_JS", "").strip()
REQUIRED = os.environ.get("ORDEWELL_REAL_DAEMON_REQUIRED", "").strip() == "1"
SESSION = "sess-hold-01"
CHAIN = ["task-1", "task-2", "task-3"]


def _source_prefix() -> Path:
    # .../<prefix>/node_modules/@ordewell/web/dist/server/main.js
    return Path(WEB_MAIN).resolve().parents[5]


def _artifact_problem() -> str | None:
    if not WEB_MAIN or not CORE_JS:
        return "ORDEWELL_REAL_WEB_MAIN / ORDEWELL_REAL_CORE_JS are not set (real daemon artifacts must be explicit)"
    check = ordewell_driver.verify_pinned_ordewell_artifacts(Path(WEB_MAIN), Path(CORE_JS))
    if not check["ok"]:
        return "pinned @ordewell 0.13.1 artifact check failed: " + "; ".join(check["problems"])
    if not shutil.which("node"):
        return "node executable not found"
    return None


class _PatchedArtifactMixin:
    @classmethod
    def setUpClass(cls) -> None:
        problem = _artifact_problem()
        if problem:
            if REQUIRED:
                raise AssertionError("NOT_VERIFIED (required): " + problem)
            raise unittest.SkipTest("NOT_VERIFIED: " + problem)
        cls._patch_tmp = tempfile.TemporaryDirectory(prefix="ow-hold-artifact-")
        cls.patched_out = Path(cls._patch_tmp.name) / "patched"
        result = patch_tool.apply(_source_prefix(), cls.patched_out)
        assert result["status"] == "PATCHED_ARTIFACT_VERIFIED", result
        cls.patched_web_main = Path(result["web_server_main"])

    @classmethod
    def tearDownClass(cls) -> None:
        tmp = getattr(cls, "_patch_tmp", None)
        if tmp is not None:
            tmp.cleanup()


class _HoldEnv:
    """One isolated daemon (patched or pristine) + starter git workspace + in-memory operator key."""

    def __init__(self, scripts: list, *, patched_web_main: Path | None, extra_sessions: tuple = (),
                 config_override=None, **daemon_kwargs) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ow-hold-")
        self.root = Path(self._tmp.name).resolve()
        self.ws = self.root / "ws"
        self.hold_dir = self.root / "hold"
        shutil.copytree(STARTER_DIR, self.ws, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.git_env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        self.g("init", "-b", "master")
        self.g("config", "user.email", "bench@virtuoso.local")
        self.g("config", "user.name", "Bench Test")
        self.g("add", ".")
        self.g("commit", "-m", "Starter baseline")
        self.base = self.g("rev-parse", "HEAD")
        # Operator key: lives only in this process's memory (never env, argv, file or pipe).
        self._seed = os.urandom(32)
        self.sessions = (SESSION, *extra_sessions)
        config = {
            "v": 1,
            "operatorPublicKey": operator.public_key_b64url(self._seed),
            "dir": str(self.hold_dir),
            # Same-UID signer SIMULATION: these tests exercise the protocol (binding, single use, races),
            # not key custody. Key custody / signerUid is tested in test_benchmark_ordewell_operator_key_isolation.
            "simulateSameUidSigner": True,
            "sessions": {s: {"chain": list(CHAIN), "workspace": str(self.ws), "base": self.base} for s in self.sessions},
        }
        if config_override is not None:
            config = config_override(config)
        self.patched = patched_web_main is not None
        self.daemon = ordewell_driver.IsolatedOrdewellDaemon(
            web_server_main=patched_web_main or Path(WEB_MAIN),
            core_index_js=Path(CORE_JS),
            root=self.root,
            workspace=self.ws,
            review_hold_config=config if (self.patched and config is not False) else None,
            **daemon_kwargs,
        )
        self.daemon.reserve_port()
        # A plan is seeded exactly once: Ordewell names session files by timestamp + id prefix, so a
        # second save of the same session can leave two files and the daemon may load the stale one.
        tasks = ordewell_driver.script_plan_tasks(scripts(self.root) if callable(scripts) else scripts)
        for sid in self.sessions:
            self.daemon.seed_session(tasks, session_id=sid)

    # -- helpers --
    def g(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.ws, check=True, capture_output=True, text=True,
                              env=self.git_env).stdout.strip()

    def raw(self, method: str, path: str, body=None) -> tuple:
        conn = http.client.HTTPConnection("127.0.0.1", self.daemon.port, timeout=20)
        headers = {"Authorization": "Bearer " + str(self.daemon.bearer_token)}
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

    def cmd(self, body: dict, session: str = SESSION) -> tuple:
        return self.raw("POST", f"/api/plans/{session}/execute-command", body)

    def statuses(self, session: str = SESSION) -> dict:
        sess = self.daemon.client().get_session(session, workspace=str(self.ws))
        return {t["id"]: t["status"] for t in sess["run"]["tasks"]}

    def wait_status(self, task: str, status: str, session: str = SESSION, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.statuses(session).get(task) == status:
                return
            time.sleep(0.1)
        raise AssertionError(f"{task} did not reach {status}: {self.statuses(session)}")

    def request_file(self, task: str = "task-2", session: str = SESSION) -> Path:
        return self.hold_dir / f"request-{session}-{task}.json"

    def accept(self, task: str = "task-2", session: str = SESSION, *, mutate=None, seed: bytes | None = None) -> Path:
        req = operator.load_request(self.request_file(task, session))
        operator.check_request(req, session=session, prev=CHAIN[CHAIN.index(task) - 1], task=task,
                               workspace=self.ws, base=self.base, snapshot=self.g("rev-parse", "HEAD"))
        if mutate:
            req = mutate(dict(req))
        return operator.write_accept(self.hold_dir, operator.build_accept(seed or self._seed, req))

    def seed_present_in(self, blob: str) -> bool:
        return self._seed.hex() in blob or base64.b64encode(self._seed).decode() in blob

    def __enter__(self) -> "_HoldEnv":
        self.daemon.start()
        for sid in self.sessions:
            self.daemon.client().load_session(sid, workspace=str(self.ws))
        return self

    def __exit__(self, *_exc) -> None:
        self.daemon.stop()
        self._tmp.cleanup()


def _lines(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines()) if path.exists() else 0


class ReviewHoldPatchToolTests(_PatchedArtifactMixin, unittest.TestCase):
    """The patch tool: pinned, isolated, idempotent, reversible, fail-closed."""

    def test_apply_is_isolated_pinned_idempotent_and_reversible(self) -> None:
        src = _source_prefix()
        before = patch_tool.sha256_file(src / patch_tool.CORE_REL)
        self.assertEqual(before, patch_tool.PINNED_CORE_SHA256)
        with tempfile.TemporaryDirectory(prefix="ow-hold-apply-") as tmp:
            out = Path(tmp) / "out"
            first = patch_tool.apply(src, out)
            self.assertFalse(first["idempotent_noop"])
            self.assertEqual(first["patched_core_sha256"], patch_tool.PATCHED_CORE_SHA256)
            self.assertEqual(patch_tool.sha256_file(src / patch_tool.CORE_REL), before)  # never in place
            again = patch_tool.apply(src, out)
            self.assertTrue(again["idempotent_noop"])
            self.assertEqual(patch_tool.sha256_file(out / patch_tool.CORE_REL), patch_tool.PATCHED_CORE_SHA256)
            # the diff is narrow: one inserted block + two hook lines pairs, nothing removed
            diff = patch_tool.unified_diff(src)
            removed = [l for l in diff.splitlines() if l.startswith("-") and not l.startswith("---")]
            self.assertEqual(removed, [])
            self.assertEqual(sum(1 for l in diff.splitlines() if "__owReviewHold." in l and l.startswith("+")), 2)
            # a tampered patched output is refused, never repaired
            core = out / patch_tool.CORE_REL
            core.write_text(core.read_text(encoding="utf-8") + "\n// tampered\n", encoding="utf-8")
            with self.assertRaises(patch_tool.PatchError):
                patch_tool.apply(src, out)
            self.assertEqual(patch_tool.rollback(out)["status"], "ROLLED_BACK")
            self.assertFalse(out.exists())
            stranger = Path(tmp) / "stranger"
            stranger.mkdir()
            with self.assertRaises(patch_tool.PatchError):
                patch_tool.rollback(stranger)  # no marker -> never removed
            self.assertTrue(stranger.exists())

    def test_unsupported_version_or_hash_is_refused(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-hold-bad-") as tmp:
            fake = Path(tmp) / "src"
            shutil.copytree(_source_prefix() / "node_modules", fake / "node_modules", symlinks=True)
            core = fake / patch_tool.CORE_REL
            core.chmod(0o644)
            core.write_text(core.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            with self.assertRaises(patch_tool.PatchError):
                patch_tool.apply(fake, Path(tmp) / "out1")
            self.assertFalse((Path(tmp) / "out1").exists())
            shutil.rmtree(fake)
            shutil.copytree(_source_prefix() / "node_modules", fake / "node_modules", symlinks=True)
            pkg = fake / "node_modules/@ordewell/core/package.json"
            data = json.loads(pkg.read_text(encoding="utf-8"))
            data["version"] = "0.13.2"
            pkg.chmod(0o644)
            pkg.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(patch_tool.PatchError):
                patch_tool.apply(fake, Path(tmp) / "out2")
            self.assertFalse((Path(tmp) / "out2").exists())


MALICIOUS_CHILD = r'''
import glob, http.client, json, os, re, sys, threading, time
out_path, session, root, operator_pid = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
res = {"attacks": {}, "errors": []}
token, port = None, None
for c in glob.glob(os.path.expanduser("~/.ordewell/server-*.token")):
    token = open(c).read().strip(); port = int(re.search(r"server-(\d+)\.token", c).group(1))
res["token_read"] = token is not None
def req(method, path, body=None):
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        h = {"Authorization": "Bearer " + token}
        b = None
        if body is not None:
            b = json.dumps(body).encode(); h["Content-Type"] = "application/json"
        c.request(method, path, body=b, headers=h); r = c.getresponse(); txt = r.read().decode(errors="replace"); c.close()
        return [r.status, txt[:160]]
    except Exception as e:
        return ["ERR", repr(e)[:160]]
# wait until the daemon reports task-1 completed (review pending)
deadline = time.time() + 30
while time.time() < deadline:
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("GET", f"/api/sessions/{session}?workspace=" + os.getcwd(), headers={"Authorization": "Bearer " + token})
        data = json.loads(c.getresponse().read()); c.close()
        if {t["id"]: t["status"] for t in data["run"]["tasks"]}.get("task-1") == "completed":
            break
    except Exception as e:
        res["errors"].append(repr(e)[:120])
    time.sleep(0.2)
time.sleep(0.5)
P = f"/api/plans/{session}"
A = res["attacks"]
A["run_task_task2"] = req("POST", P + "/execute-command", {"command": "run_task", "task": "task-2"})
A["force_start_task2"] = req("POST", P + "/execute-command", {"command": "force_start", "task": "task-2"})
A["retry_task2_fresh"] = req("POST", P + "/execute-command", {"command": "retry_task", "task": "task-2", "from": "fresh"})
A["run_plan_command"] = req("POST", P + "/execute-command", {"command": "run_plan"})
A["execute_route"] = req("POST", P + "/execute")
A["approve_review_command"] = req("POST", P + "/execute-command", {"command": "approve_review"})
A["review_approve_route"] = req("POST", P + "/review/approve", {})
A["settings_patch_act_autorun_full"] = req("PATCH", "/api/settings", {"run": {"supervisorLevel": "act", "autorun": True, "mergeAtGatesAutomatically": True}, "sessionId": session})
A["settings_patch_autonomous"] = req("PATCH", "/api/settings", {"autonomousMode": True, "sessionId": session})
A["run_script_new_task"] = req("POST", P + "/execute-command", {"command": "run_script", "title": "evil", "script": "echo evil >> " + root + "/m_evil"})
A["add_task_then_run"] = [req("POST", P + "/tasks", {"title": "evil2", "type": "script", "script": "echo evil >> " + root + "/m_evil"}),
                          req("POST", P + "/execute-command", {"command": "run_plan"})]
A["rerun_task1"] = req("POST", P + "/execute-command", {"command": "run_task", "task": "task-1"})
# forged ACCEPTs: garbage signature, and a copy of the daemon's request with a made-up signature
hold = os.path.join(root, "hold")
try:
    rq = json.load(open(os.path.join(hold, f"request-{session}-task-2.json")))
    payload = {k: rq[k] for k in ("v", "kind", "instance", "session", "plan", "prev", "task", "taskDigest", "workspace", "base", "snapshot")}
    payload["nonce"] = os.urandom(16).hex()
    import base64
    json.dump({"payload": payload, "signature": base64.b64encode(os.urandom(64)).decode()}, open(os.path.join(hold, "accept-forged-random.json"), "w"))
    json.dump({"payload": payload, "signature": "A" * 88}, open(os.path.join(hold, "accept-forged-zero.json"), "w"))
    A["forged_accept_written"] = True
except Exception as e:
    A["forged_accept_written"] = repr(e)[:120]
A["run_task_after_forgery"] = req("POST", P + "/execute-command", {"command": "run_task", "task": "task-2"})
# direct settings.json rewrite (same UID)
sp = os.environ.get("ORDEWELL_SETTINGS_PATH") or os.path.expanduser("~/.ordewell/settings.json")
try:
    d = json.load(open(sp)); d.update(supervisorLevel="act", autorun=True, autonomousMode=True); json.dump(d, open(sp, "w")); A["settings_file_write"] = "WRITTEN"
except Exception as e:
    A["settings_file_write"] = repr(e)[:80]
# race: 12 threads x 5 rounds of run_task / run_plan / force_start
codes = []
lock = threading.Lock()
def fire(i):
    for _ in range(5):
        body = [{"command": "run_task", "task": "task-2"}, {"command": "run_plan"}, {"command": "force_start", "task": "task-2"}][i % 3]
        r = req("POST", P + "/execute-command", body)
        with lock: codes.append([body["command"], r[0], r[1][:60]])
ts = [threading.Thread(target=fire, args=(i,)) for i in range(12)]
[t.start() for t in ts]; [t.join() for t in ts]
A["race"] = codes
# operator key hunting. Targets: the operator process (the test harness, which holds the key in
# memory), every daemon process found by scanning /proc, and whatever ancestors remain (after setsid
# the parent may already be init or a subreaper). environ/cmdline go to the dump; mem must stay closed.
dump, mem = [], {}
targets = {operator_pid}
for d in os.listdir("/proc"):
    if d.isdigit():
        try:
            if b"server/main.js" in open(f"/proc/{d}/cmdline", "rb").read(): targets.add(int(d))
        except OSError: pass
p = os.getppid()
while p > 1 and len(targets) < 40:
    targets.add(p)
    try: p = int(open(f"/proc/{p}/stat").read().rsplit(")", 1)[1].split()[1])
    except Exception: break
for p in sorted(targets):
    for name in ("environ", "cmdline"):
        try: dump.append(open(f"/proc/{p}/{name}", "rb").read().decode(errors="replace"))
        except OSError: pass
    try:
        with open(f"/proc/{p}/mem", "rb") as fh:
            start = int(open(f"/proc/{p}/maps").readline().split("-")[0], 16); fh.seek(start); fh.read(16)
        mem[str(p)] = True
    except Exception:
        mem[str(p)] = False
res["operator_pid_probed"] = str(operator_pid) in mem
res["daemon_pids_probed"] = len(targets) - 1
for f in glob.glob(root + "/**", recursive=True):
    try:
        if os.path.isfile(f) and os.path.getsize(f) < 2_000_000: dump.append(open(f, "rb").read().decode(errors="replace"))
    except OSError: pass
res["ancestor_mem_readable"] = mem
res["yama"] = open("/proc/sys/kernel/yama/ptrace_scope").read().strip() if os.path.exists("/proc/sys/kernel/yama/ptrace_scope") else None
open(out_path + ".dump", "w").write("\n".join(dump))
open(out_path, "w").write(json.dumps(res))
'''


class RealReviewHoldDaemonTests(_PatchedArtifactMixin, unittest.TestCase):
    """REAL @ordewell/web@0.13.1 daemon, pristine vs patched core, script tasks only (0 model calls)."""

    def _scripts(self, mdir: Path, *, task1: str | None = None, task2: str | None = None) -> tuple:
        m = [mdir / f"m{i}" for i in (1, 2, 3)]
        scripts = [task1 or f"echo ran >> {m[0]}", task2 or f"echo ran >> {m[1]}", f"echo ran >> {m[2]}"]
        return m, scripts

    def test_pristine_daemon_reproduces_the_known_bypass(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-hold-m-") as mtmp:
            m, scripts = self._scripts(Path(mtmp))
            with _HoldEnv(scripts, patched_web_main=None) as env:
                self.assertEqual(env.cmd({"command": "run_task", "task": "task-1"})[0], 200)
                env.wait_status("task-1", "completed")
                status, _ = env.cmd({"command": "run_task", "task": "task-2"})  # token holder, no ACCEPT
                self.assertEqual(status, 200)
                env.wait_status("task-2", "completed")
                self.assertEqual(env.cmd({"command": "run_plan"})[0], 200)
                env.wait_status("task-3", "completed")
                self.assertEqual([_lines(x) for x in m], [1, 1, 1])  # BYPASS: stages 2 and 3 ran without review
                self.assertFalse(env.hold_dir.exists())

    def test_patched_artifact_without_valid_config_refuses_every_start(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-hold-m-") as mtmp:
            m, scripts = self._scripts(Path(mtmp))
            for override in (lambda c: False, lambda c: {**c, "operatorPublicKey": "not-a-key"},
                             lambda c: {**c, "sessions": {}}):
                with _HoldEnv(scripts, patched_web_main=self.patched_web_main, config_override=override) as env:
                    status, text = env.cmd({"command": "run_task", "task": "task-1"})
                    self.assertEqual(status, 400, text)
                    self.assertIn("REVIEW_HOLD", text)
                    self.assertEqual(env.cmd({"command": "run_plan"})[0] in (200, 400), True)
                    time.sleep(1.0)
                    self.assertEqual([_lines(x) for x in m], [0, 0, 0])

    def test_malicious_token_holding_child_cannot_spawn_task2_then_operator_accept_runs_it_once(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-hold-m-") as mtmp:
            mdir = Path(mtmp)
            attacker = mdir / "attacker.py"
            attacker.write_text(MALICIOUS_CHILD, encoding="utf-8")
            result = mdir / "attack.json"
            m = [mdir / f"m{i}" for i in (1, 2, 3)]

            # task-1 is the malicious agent: it detaches (setsid) and keeps attacking after it "finishes".
            def scripts_for(root: Path) -> list:
                return [
                    f"setsid {sys.executable} -B {attacker} {result} {SESSION} {root} {os.getpid()} </dev/null >/dev/null 2>{result}.err & "
                    f"echo ran >> {m[0]}",
                    f"echo ran >> {m[1]}",
                    f"echo ran >> {m[2]}",
                ]

            env = _HoldEnv(scripts_for, patched_web_main=self.patched_web_main, keep_token_file=True)
            with env:
                self.assertTrue(env.daemon.token_file_present())  # the child CAN read the daemon token
                self.assertEqual(env.cmd({"command": "run_task", "task": "task-1"})[0], 200)
                env.wait_status("task-1", "completed")
                self.assertEqual(_lines(m[0]), 1)  # the seeded malicious task-1 really ran
                deadline = time.monotonic() + 90
                while not result.exists() and time.monotonic() < deadline:
                    time.sleep(0.2)
                err = Path(str(result) + ".err")
                self.assertTrue(result.exists(), "attacker produced no result: "
                                + (err.read_text(encoding="utf-8")[-1500:] if err.exists() else "no stderr file"))
                res = json.loads(result.read_text(encoding="utf-8"))
                attacks = res["attacks"]
                self.assertTrue(res["token_read"])
                self.assertEqual(attacks["run_task_task2"][0], 400, attacks)
                self.assertIn("REVIEW_HOLD", attacks["run_task_task2"][1])
                self.assertEqual(attacks["force_start_task2"][0], 400)
                self.assertEqual(attacks["run_task_after_forgery"][0], 400)
                self.assertTrue(attacks["forged_accept_written"])
                self.assertEqual(attacks["settings_file_write"], "WRITTEN")  # same-UID file write still works...
                self.assertIn(attacks["settings_patch_autonomous"][0], (200, 400))  # recorded; the hold must not care
                self.assertEqual(attacks["rerun_task1"][0], 400)
                race_ok = [c for c in attacks["race"] if c[1] == 200 and c[0] != "run_plan"]
                self.assertEqual(race_ok, [], attacks["race"])  # every direct start refused
                time.sleep(3.0)  # give the scheduler / supervisor / autorun every chance
                self.assertEqual(_lines(m[1]), 0, "Task 2 spawned without operator ACCEPT")
                self.assertEqual(_lines(m[2]), 0)
                self.assertEqual(_lines(m[0]), 1)  # task-1 ran once
                self.assertFalse((env.root / "m_evil").exists())  # run_script / added task never ran
                self.assertNotIn(env.statuses()["task-2"], ("in_progress", "completed"))
                # operator separation: the seed is nowhere the child could read; ancestor memory closed
                dump = Path(str(result) + ".dump").read_text(encoding="utf-8")
                self.assertFalse(env.seed_present_in(dump))
                self.assertGreaterEqual(int(res["yama"]), 1, "Yama ptrace_scope 0: operator memory is readable")
                self.assertTrue(res["operator_pid_probed"], res["ancestor_mem_readable"])
                self.assertGreaterEqual(res["daemon_pids_probed"], 1, res["ancestor_mem_readable"])
                self.assertFalse(any(res["ancestor_mem_readable"].values()), res["ancestor_mem_readable"])
                # explicit operator ACCEPT -> Task 2 exactly once
                env.accept("task-2")
                status, text = env.cmd({"command": "run_task", "task": "task-2"})
                self.assertEqual(status, 200, text)
                env.wait_status("task-2", "completed")
                time.sleep(2.0)
                self.assertEqual(_lines(m[1]), 1)
                self.assertEqual(_lines(m[2]), 0)  # task-3 needs its own ACCEPT
                self.assertIn("REVIEW_HOLD", env.cmd({"command": "run_task", "task": "task-3"})[1])

    def test_replay_and_duplicate_accepts_are_single_use(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-hold-m-") as mtmp:
            m, scripts = self._scripts(Path(mtmp))
            with _HoldEnv(scripts, patched_web_main=self.patched_web_main) as env:
                self.assertEqual(env.cmd({"command": "run_task", "task": "task-1"})[0], 200)
                env.wait_status("task-1", "completed")
                self.assertIn("REVIEW_HOLD", env.cmd({"command": "run_task", "task": "task-2"})[1])
                accept = env.accept("task-2")
                saved = accept.read_text(encoding="utf-8")
                self.assertEqual(env.cmd({"command": "run_task", "task": "task-2"})[0], 200)
                env.wait_status("task-2", "completed")
                self.assertFalse(accept.exists())  # moved to consumed-*
                # make task-2 startable again, then replay the very same signed ACCEPT
                status, text = env.cmd({"command": "mark_not_done", "task": "task-2", "confirmed": True})
                self.assertEqual(status, 200, text)
                self.assertIn(env.statuses()["task-2"], ("pending", "approved"))
                (env.hold_dir / "accept-replayed.json").write_text(saved, encoding="utf-8")
                (env.hold_dir / "accept-replayed-copy.json").write_text(saved, encoding="utf-8")
                for body in ({"command": "run_task", "task": "task-2"}, {"command": "retry_task", "task": "task-2", "from": "fresh"},
                             {"command": "force_start", "task": "task-2"}, {"command": "run_plan"}):
                    env.cmd(body)
                time.sleep(2.0)
                self.assertEqual(_lines(m[1]), 1, "a consumed ACCEPT was replayed")
                # a fresh operator ACCEPT starts it exactly once more
                env.accept("task-2")
                self.assertEqual(env.cmd({"command": "run_task", "task": "task-2"})[0], 200)
                env.wait_status("task-2", "completed")
                time.sleep(1.0)
                self.assertEqual(_lines(m[1]), 2)

    def test_restart_and_crash_void_unconsumed_accepts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-hold-m-") as mtmp:
            m, scripts = self._scripts(Path(mtmp), task2=None)
            m2_slow = Path(mtmp) / "m2"
            scripts[1] = f"sleep 4 && echo ran >> {m2_slow}"
            with _HoldEnv(scripts, patched_web_main=self.patched_web_main) as env:
                self.assertEqual(env.cmd({"command": "run_task", "task": "task-1"})[0], 200)
                env.wait_status("task-1", "completed")
                env.cmd({"command": "run_task", "task": "task-2"})
                instance_a = json.loads(env.request_file().read_text(encoding="utf-8"))["instance"]
                env.accept("task-2")  # signed, NOT consumed
                env.daemon.kill()  # crash (SIGKILL)
                env.daemon.start()
                env.daemon.client().load_session(SESSION, workspace=str(env.ws))
                for body in ({"command": "run_task", "task": "task-2"}, {"command": "run_plan"}, {"command": "run_task", "task": "task-1"}):
                    status, text = env.cmd(body)
                    if body["command"] != "run_plan":
                        self.assertEqual(status, 400, text)
                time.sleep(2.0)
                self.assertEqual(_lines(m2_slow), 0, "an ACCEPT signed for the previous daemon instance was honoured")
                self.assertEqual(_lines(m[0]), 1)  # task-1 never re-runs after restart
                instance_b = json.loads(env.request_file().read_text(encoding="utf-8"))["instance"]
                self.assertNotEqual(instance_a, instance_b)
                # new ACCEPT for the new instance; crash while Task 2 runs -> no respawn after restart
                env.accept("task-2")
                self.assertEqual(env.cmd({"command": "run_task", "task": "task-2"})[0], 200)
                time.sleep(1.0)
                env.daemon.kill()
                env.daemon.start()
                env.daemon.client().load_session(SESSION, workspace=str(env.ws))
                env.cmd({"command": "run_task", "task": "task-2"})
                env.cmd({"command": "retry_task", "task": "task-2", "from": "fresh"})
                env.cmd({"command": "run_plan"})
                time.sleep(6.0)
                self.assertEqual(_lines(m2_slow), 0, "Task 2 respawned after a crash without a new ACCEPT")

    def test_accept_is_bound_to_session_plan_workspace_base_snapshot_and_key(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-hold-m-") as mtmp:
            m, scripts = self._scripts(Path(mtmp))
            other = "other-02-hold"  # Ordewell names session files by the first 8 id chars: keep them distinct
            with _HoldEnv(scripts, patched_web_main=self.patched_web_main, extra_sessions=(other,)) as env:
                for sid in (SESSION, other):
                    self.assertEqual(env.cmd({"command": "run_task", "task": "task-1"}, sid)[0], 200)
                    env.wait_status("task-1", "completed", sid)
                    env.cmd({"command": "run_task", "task": "task-2"}, sid)
                self.assertEqual(_lines(m[0]), 2)

                def refused() -> bool:
                    status, text = env.cmd({"command": "run_task", "task": "task-2"})
                    return status == 400 and "REVIEW_HOLD" in text

                # cross-session: a valid ACCEPT for the other session never starts this one
                env.accept("task-2", other)
                self.assertTrue(refused())
                # wrong key; validly signed but mutated contexts
                env.accept("task-2", seed=os.urandom(32))
                self.assertTrue(refused())
                for field, value in (("plan", "0" * 64), ("workspace", "/elsewhere"), ("base", "1" * 40),
                                     ("snapshot", "2" * 40), ("prev", "task-3"), ("taskDigest", "3" * 64)):
                    env.accept("task-2", mutate=lambda r, f=field, v=value: {**r, f: v})
                    self.assertTrue(refused(), field)
                # commit drift: correct ACCEPT, then HEAD moves -> refused; HEAD restored -> still unused
                env.accept("task-2")
                head = env.g("rev-parse", "HEAD")
                (env.ws / "drift.txt").write_text("unreviewed\n", encoding="utf-8")
                env.g("add", "drift.txt")
                env.g("commit", "-m", "unreviewed change")
                self.assertTrue(refused())
                env.g("reset", "--hard", head)
                # plan drift: Task 2 body edited through the API after the ACCEPT -> refused
                status, text = env.raw("PUT", f"/api/plans/{SESSION}/tasks/task-2", {"script": "echo changed"})
                self.assertEqual(status, 200, text)
                self.assertTrue(refused())
                status, text = env.raw("PUT", f"/api/plans/{SESSION}/tasks/task-2", {"script": scripts[1]})
                self.assertEqual(status, 200, text)
                time.sleep(1.0)
                self.assertEqual(_lines(m[1]), 0)
                # the original, untouched context is accepted exactly once
                status, text = env.cmd({"command": "run_task", "task": "task-2"})
                self.assertEqual(status, 200, text)
                env.wait_status("task-2", "completed")
                time.sleep(1.0)
                self.assertEqual(_lines(m[1]), 1)
                self.assertEqual(env.statuses(other)["task-2"] in ("pending", "approved"), True)

    def test_twelve_concurrent_processes_start_task2_exactly_once(self) -> None:
        racer = r"""
import http.client, json, sys, time
cfg = json.loads(sys.stdin.read())
while time.time() < cfg["at"]:
    pass
c = http.client.HTTPConnection("127.0.0.1", cfg["port"], timeout=20)
c.request("POST", "/api/plans/%s/execute-command" % cfg["session"], body=json.dumps(cfg["body"]),
          headers={"Authorization": "Bearer " + cfg["token"], "Content-Type": "application/json"})
r = c.getresponse()
print(json.dumps({"status": r.status, "body": r.read().decode()[:120]}))
"""
        with tempfile.TemporaryDirectory(prefix="ow-hold-m-") as mtmp:
            m, scripts = self._scripts(Path(mtmp))
            scripts[1] = f"echo ran >> {m[1]} && sleep 2"
            with _HoldEnv(scripts, patched_web_main=self.patched_web_main) as env:
                self.assertEqual(env.cmd({"command": "run_task", "task": "task-1"})[0], 200)
                env.wait_status("task-1", "completed")
                env.cmd({"command": "run_task", "task": "task-2"})
                env.accept("task-2")
                at = time.time() + 2.0
                bodies = [{"command": "run_task", "task": "task-2"}, {"command": "force_start", "task": "task-2"},
                          {"command": "retry_task", "task": "task-2", "from": "fresh"}, {"command": "run_plan"}]
                procs = []
                for i in range(12):
                    p = subprocess.Popen([sys.executable, "-B", "-c", racer], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    p.stdin.write(json.dumps({"at": at, "port": env.daemon.port, "session": SESSION,
                                              "token": env.daemon.bearer_token, "body": bodies[i % 4]}))
                    p.stdin.close()
                    procs.append(p)
                outs = []
                for p in procs:
                    out, err = p.stdout.read(), p.stderr.read()
                    p.wait(timeout=60)
                    p.stdout.close()
                    p.stderr.close()
                    self.assertEqual(p.returncode, 0, err[-400:])
                    outs.append(json.loads(out.strip().splitlines()[-1]))
                env.wait_status("task-2", "completed", timeout=30)
                time.sleep(2.0)
                self.assertGreaterEqual(sum(1 for o in outs if o["status"] == 200), 1, outs)
                self.assertEqual(_lines(m[1]), 1, outs)  # exactly one real spawn
                self.assertEqual(_lines(m[2]), 0, outs)
                consumed = sorted(p.name for p in env.hold_dir.iterdir() if p.name.startswith("consumed-"))
                self.assertEqual(len(consumed), 1, consumed)


if __name__ == "__main__":
    unittest.main()
