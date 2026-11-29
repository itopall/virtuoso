"""Pre-push hook hardening (Phase 25F.3D.1, ADR 0031): F1 (ancestor directories) and F2
(verify-then-use swap) in virtuoso/remote/prepush_hooks.py, the staged private copy, its
cleanup, and the provider wiring (stage after the policy, staged path to git, URL re-check
after the push).

No git push anywhere: the provider tests use a fake process runner that answers the
policy's read-only queries and records the push call instead of running git. Every hook
directory lives in a private (0700) directory from ``tempfile.mkdtemp``.
"""
import contextlib
import hashlib
import os
import shutil
import stat
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from virtuoso.remote import prepush_hooks as ph  # noqa: E402
from virtuoso.remote.git import GitRemoteDeliveryProvider  # noqa: E402

UID, GID = os.getuid(), os.getgid()


def sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


class HookDir(unittest.TestCase):
    """An operator hook directory with pinned files under a private (0700) test root."""

    def setUp(self):
        self.t = os.path.realpath(tempfile.mkdtemp(prefix="prepush-hardening-"))
        self.d = self.make(self.t)
        self.pins = ph.parse_pins(f"pre-push={self.sha('pre-push')},git-guard/pre_push_guard.py={self.sha('git-guard/pre_push_guard.py')}")
        self.stage_root = os.path.join(self.t, "stage-root")
        os.mkdir(self.stage_root, 0o700)

    def tearDown(self):
        for current, dirs, _ in os.walk(self.t):
            for n in dirs:
                with contextlib.suppress(OSError):
                    os.chmod(os.path.join(current, n), 0o700)
        os.chmod(self.t, 0o700)
        shutil.rmtree(self.t, ignore_errors=True)

    @staticmethod
    def make(parent, hook=b"#!/bin/sh\nexit 0\n"):
        d = os.path.join(parent, "hooks")
        os.makedirs(os.path.join(d, "git-guard"))
        with open(os.path.join(d, "pre-push"), "wb") as f:
            f.write(hook)
        with open(os.path.join(d, "git-guard", "pre_push_guard.py"), "wb") as f:
            f.write(b"# guard\n")
        for p, m in ((d, 0o755), (os.path.join(d, "git-guard"), 0o755), (os.path.join(d, "pre-push"), 0o755),
                     (os.path.join(d, "git-guard", "pre_push_guard.py"), 0o644)):
            os.chmod(p, m)
        return d

    def sha(self, rel):
        with open(os.path.join(self.d, rel), "rb") as f:
            return sha_bytes(f.read())

    def stages(self):
        return sorted(n for n in os.listdir(self.stage_root) if n.startswith(ph.STAGE_PREFIX))


# ---------------------------------------------------------------- F1: ancestors
def st(mode, uid=UID, gid=GID):
    return os.stat_result((mode, 0, 0, 1, uid, gid, 0, 0, 0, 0))


DIR = stat.S_IFDIR


class Ancestors(unittest.TestCase):
    """ancestors_problem on synthetic owners and modes (paths need not exist)."""

    def check(self, table, path="/a/b/hooks"):
        def fake(p):
            return table[p]
        with mock.patch.object(ph, "_lstat", fake):
            return ph.ancestors_problem(path)

    def chain(self, **over):
        t = {"/": st(DIR | 0o755, 0, 0), "/a": st(DIR | 0o755, 0, 0), "/a/b": st(DIR | 0o755),
             "/a/b/hooks": st(DIR | 0o755)}
        t.update(over)
        return t

    def test_private_chain_accepted(self):
        self.assertIsNone(self.check(self.chain()))

    def test_world_writable_parent_refused(self):
        self.assertEqual(self.check(self.chain(**{"/a/b": st(DIR | 0o777)})), "prepush_hooks_parent_unsafe")

    def test_sticky_world_writable_over_own_entry_accepted(self):
        self.assertIsNone(self.check(self.chain(**{"/a": st(DIR | 0o1777, 0, 0)})))

    def test_sticky_world_writable_over_foreign_entry_refused(self):
        # the entry directly below the sticky directory belongs to someone else: they may rename it
        t = {"/": st(DIR | 0o755, 0, 0), "/s": st(DIR | 0o1777, 0, 0), "/s/hooks": st(DIR | 0o755, uid=4242)}
        self.assertEqual(self.check(t, "/s/hooks"), "prepush_hooks_parent_unsafe")

    def test_ancestor_owned_by_another_user_refused(self):
        self.assertEqual(self.check(self.chain(**{"/a": st(DIR | 0o755, uid=4242)})), "prepush_hooks_parent_unsafe")

    def test_ancestor_not_a_directory_refused(self):
        self.assertEqual(self.check(self.chain(**{"/a": st(stat.S_IFLNK | 0o777, 0, 0)})), "prepush_hooks_parent_unsafe")

    def test_group_writable_private_group_accepted(self):
        with mock.patch.object(ph, "_private_group", lambda gid: gid == GID):
            self.assertIsNone(self.check(self.chain(**{"/a/b": st(DIR | 0o775)})))

    def test_group_writable_shared_group_refused(self):
        with mock.patch.object(ph, "_private_group", lambda gid: False):
            self.assertEqual(self.check(self.chain(**{"/a/b": st(DIR | 0o775, gid=4)})), "prepush_hooks_parent_unsafe")

    def test_group_writable_sticky_over_own_entry_accepted(self):
        with mock.patch.object(ph, "_private_group", lambda gid: False):
            self.assertIsNone(self.check(self.chain(**{"/a": st(DIR | 0o1775, 0, 4)})))

    def test_private_group_rules(self):
        me = SimpleNamespace(pw_name="svc", pw_uid=UID, pw_gid=GID)
        other = SimpleNamespace(pw_name="other", pw_uid=UID + 1, pw_gid=GID)
        with mock.patch.object(ph.pwd, "getpwuid", lambda uid: me), \
                mock.patch.object(ph.grp, "getgrgid", lambda gid: SimpleNamespace(gr_mem=[])), \
                mock.patch.object(ph.pwd, "getpwall", lambda: [me]):
            self.assertTrue(ph._private_group(GID))
            self.assertFalse(ph._private_group(GID + 7))  # not the user's primary group
        with mock.patch.object(ph.pwd, "getpwuid", lambda uid: me), \
                mock.patch.object(ph.grp, "getgrgid", lambda gid: SimpleNamespace(gr_mem=["other"])), \
                mock.patch.object(ph.pwd, "getpwall", lambda: [me]):
            self.assertFalse(ph._private_group(GID))      # another member
        with mock.patch.object(ph.pwd, "getpwuid", lambda uid: me), \
                mock.patch.object(ph.grp, "getgrgid", lambda gid: SimpleNamespace(gr_mem=[])), \
                mock.patch.object(ph.pwd, "getpwall", lambda: [me, other]):
            self.assertFalse(ph._private_group(GID))      # another user's primary group


class AncestorsOnDisk(HookDir):
    def test_f1_world_writable_parent_now_refused(self):
        shared = os.path.join(self.t, "shared")
        os.mkdir(shared)
        os.chmod(shared, 0o777)
        d = self.make(shared)
        self.assertEqual(ph.verify(d, self.pins), "prepush_hooks_parent_unsafe")

    def test_private_test_root_accepted(self):
        self.assertIsNone(ph.verify(self.d, self.pins))

    def test_symlinked_ancestor_refused(self):
        link = os.path.join(self.t, "link")
        os.symlink(self.t, link)
        self.assertEqual(ph.verify(os.path.join(link, "hooks"), self.pins), "prepush_hooks_dir_symlink")


# ---------------------------------------------------------------- links
class Links(HookDir):
    def test_hardlinked_hook_refused_by_verify(self):
        os.link(os.path.join(self.d, "pre-push"), os.path.join(self.t, "second-name"))
        self.assertEqual(ph.verify(self.d, self.pins), "prepush_hook_hardlinked")

    def test_hardlinked_hook_refused_when_read(self):
        os.link(os.path.join(self.d, "git-guard", "pre_push_guard.py"), os.path.join(self.t, "second-name"))
        with self.assertRaises(ph.HookStageError) as raised:
            ph._read_pinned(self.d, self.pins)
        self.assertEqual(raised.exception.reason, "prepush_hook_hardlinked")

    def test_symlinked_file_never_followed_when_read(self):
        guard = os.path.join(self.d, "git-guard", "pre_push_guard.py")
        same = os.path.join(self.t, "same-content.py")
        shutil.copyfile(guard, same)
        os.chmod(same, 0o644)
        os.unlink(guard)
        os.symlink(same, guard)  # identical bytes behind a link: still refused
        with self.assertRaises(ph.HookStageError) as raised:
            ph._read_pinned(self.d, self.pins)
        self.assertEqual(raised.exception.reason, "prepush_hooks_unreadable")

    def test_writable_file_refused_when_read(self):
        os.chmod(os.path.join(self.d, "pre-push"), 0o775)
        with self.assertRaises(ph.HookStageError) as raised:
            ph._read_pinned(self.d, self.pins)
        self.assertEqual(raised.exception.reason, "prepush_hooks_dir_unsafe")

    def test_fifo_refused(self):
        guard = os.path.join(self.d, "git-guard", "pre_push_guard.py")
        os.unlink(guard)
        os.mkfifo(guard, 0o644)
        self.assertEqual(ph.verify(self.d, self.pins), "prepush_hook_missing")


# ---------------------------------------------------------------- F2: staging
class Staging(HookDir):
    def test_private_read_only_copy_with_pinned_bytes(self):
        with ph.staged(self.d, self.pins, self.stage_root) as s:
            self.assertNotEqual(s, self.d)
            self.assertTrue(os.path.basename(s).startswith(ph.STAGE_PREFIX))
            for rel in ph.FILES:
                with open(os.path.join(s, rel), "rb") as f:
                    self.assertEqual(sha_bytes(f.read()), self.pins[rel])
                self.assertEqual(os.lstat(os.path.join(s, rel)).st_nlink, 1)
            modes = {rel: stat.S_IMODE(os.lstat(os.path.join(s, rel)).st_mode)
                     for rel in ("", "git-guard", "pre-push", "git-guard/pre_push_guard.py")}
            self.assertEqual(modes, {"": 0o500, "git-guard": 0o500, "pre-push": 0o700,
                                     "git-guard/pre_push_guard.py": 0o600})
            self.assertEqual(os.lstat(s).st_uid, UID)
        self.assertEqual(self.stages(), [])

    def test_f2_change_after_staging_does_not_reach_the_copy(self):
        with ph.staged(self.d, self.pins, self.stage_root) as s:
            os.chmod(os.path.join(self.d, "pre-push"), 0o755)
            with open(os.path.join(self.d, "pre-push"), "ab") as f:
                f.write(b"# swapped after verification\n")
            with open(os.path.join(s, "pre-push"), "rb") as f:
                self.assertEqual(sha_bytes(f.read()), self.pins["pre-push"])

    def test_change_before_staging_refused(self):
        with open(os.path.join(self.d, "pre-push"), "ab") as f:
            f.write(b"# changed\n")
        with self.assertRaises(ph.HookStageError) as raised:
            with ph.staged(self.d, self.pins, self.stage_root):
                self.fail("must not yield")
        self.assertEqual(raised.exception.reason, "prepush_hook_sha_mismatch")
        self.assertEqual(self.stages(), [])

    # H18: only verify() checks ancestors and unexpected entries; _read_pinned() does not.
    # Pinned bytes are intact here, so staging must still refuse on verify() alone.
    def test_unsafe_ancestor_refused_at_staging(self):
        shared = os.path.join(self.t, "shared")
        os.mkdir(shared)
        os.chmod(shared, 0o777)
        d = self.make(shared)
        with self.assertRaises(ph.HookStageError) as raised:
            with ph.staged(d, self.pins, self.stage_root):
                self.fail("must not yield")
        self.assertEqual(raised.exception.reason, "prepush_hooks_parent_unsafe")
        self.assertEqual(self.stages(), [])

    def test_unexpected_entry_refused_at_staging(self):
        extra = os.path.join(self.d, "post-checkout")
        with open(extra, "wb") as f:
            f.write(b"#!/bin/sh\nexit 0\n")
        os.chmod(extra, 0o644)  # safe owner/mode (umask may leave 0664), so only the ENTRIES check can refuse
        self.assertIsNone(ph.ancestors_problem(self.d))
        with self.assertRaises(ph.HookStageError) as raised:
            with ph.staged(self.d, self.pins, self.stage_root):
                self.fail("must not yield")
        self.assertEqual(raised.exception.reason, "prepush_hooks_unexpected_entry")
        self.assertEqual(self.stages(), [])

    def test_copy_uses_the_bytes_that_were_hashed(self):
        real_mkdtemp = tempfile.mkdtemp

        def mkdtemp_then_swap(*a, **kw):  # runs after the read, before the write
            with open(os.path.join(self.d, "pre-push"), "ab") as f:
                f.write(b"# swapped between read and write\n")
            return real_mkdtemp(*a, **kw)
        with mock.patch.object(ph.tempfile, "mkdtemp", mkdtemp_then_swap):
            with ph.staged(self.d, self.pins, self.stage_root) as s:
                with open(os.path.join(s, "pre-push"), "rb") as f:
                    self.assertEqual(sha_bytes(f.read()), self.pins["pre-push"])
        self.assertEqual(self.stages(), [])

    def test_corrupted_copy_refused_and_removed(self):
        real = ph._write_new
        with mock.patch.object(ph, "_write_new", lambda path, data, mode: real(path, data + b"x", mode)):
            with self.assertRaises(ph.HookStageError) as raised:
                with ph.staged(self.d, self.pins, self.stage_root):
                    self.fail("must not yield")
        self.assertEqual(raised.exception.reason, "prepush_stage_mismatch")
        self.assertEqual(self.stages(), [])

    def test_planted_entry_in_stage_never_followed(self):
        victim = os.path.join(self.t, "victim")
        with open(victim, "w") as f:
            f.write("untouched\n")
        planted = os.path.join(self.stage_root, ph.STAGE_PREFIX + "planted")

        def predictable(*a, **kw):
            os.mkdir(planted, 0o700)
            os.symlink(victim, os.path.join(planted, "pre-push"))
            return planted
        with mock.patch.object(ph.tempfile, "mkdtemp", predictable):
            with self.assertRaises(ph.HookStageError) as raised:
                with ph.staged(self.d, self.pins, self.stage_root):
                    self.fail("must not yield")
        self.assertEqual(raised.exception.reason, "prepush_stage_failed")
        with open(victim) as f:
            self.assertEqual(f.read(), "untouched\n")
        self.assertFalse(os.path.exists(planted))

    def test_unsafe_stage_root_refused(self):
        os.chmod(self.stage_root, 0o777)
        with self.assertRaises(ph.HookStageError) as raised:
            with ph.staged(self.d, self.pins, self.stage_root):
                self.fail("must not yield")
        self.assertEqual(raised.exception.reason, "prepush_stage_unsafe")
        self.assertEqual(self.stages(), [])

    def test_removed_on_exception(self):
        with self.assertRaises(RuntimeError):
            with ph.staged(self.d, self.pins, self.stage_root):
                raise RuntimeError("push crashed")
        self.assertEqual(self.stages(), [])

    def test_off_mode_is_devnull_and_stages_nothing(self):
        with ph.hooks_path_for(ph.HookSetup("off")) as path:
            self.assertEqual(path, os.devnull)
        self.assertEqual(self.stages(), [])


# ---------------------------------------------------------------- provider wiring (fake runner, no git)
URL = "https://example.invalid/acme/demo.git"
C2 = "a" * 40


class FakeRunner:
    """Answers the policy's read-only queries and records the push instead of running git."""

    def __init__(self, test, stage_root, *, push_result="ok", url_after=URL, raise_on_push=None):
        self.test, self.stage_root = test, stage_root
        self.push_result, self.url_after, self.raise_on_push = push_result, url_after, raise_on_push
        self.calls, self.pushed = [], False

    def run(self, argv, **kw):
        env = kw["environment"]
        hooks = [env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))
                 if env[f"GIT_CONFIG_KEY_{i}"] == "core.hooksPath"]
        args = [a for a in argv[1:]]
        stages_now = sorted(n for n in os.listdir(self.stage_root) if n.startswith(ph.STAGE_PREFIX))
        self.calls.append((args, hooks, stages_now))
        ok = SimpleNamespace(success=True, exit_code=0, stdout="", stderr="", error_type=None, duration_seconds=0.01)
        if args[:1] == ["push"]:
            if self.raise_on_push:
                raise self.raise_on_push
            self.pushed = True
            self.push_view = {rel: os.path.exists(os.path.join(hooks[0], rel)) for rel in ph.FILES} if hooks[0] != os.devnull else None
            if self.push_result == "timeout":
                return SimpleNamespace(success=False, exit_code=None, stdout="", stderr="", error_type="timeout",
                                       duration_seconds=60.0)
            return ok
        if args[:2] == ["remote", "get-url"]:
            ok.stdout = (self.url_after if self.pushed else URL) + "\n"
            return ok
        if args[:2] == ["ls-remote", "--symref"]:
            ok.stdout = f"ref: refs/heads/main\tHEAD\n{C2}\tHEAD\n"
            return ok
        if args[:2] == ["ls-remote", "--heads"]:
            return ok
        raise AssertionError(f"unexpected git call {args}")


class ProviderWiring(HookDir):
    def provider(self, runner):
        return GitRemoteDeliveryProvider(process_runner=runner, protected_branches=())

    def required_env(self):
        return {"VIRTUOSO_PREPUSH_HOOKS": "required", "VIRTUOSO_PREPUSH_HOOKS_DIR": self.d,
                "VIRTUOSO_PREPUSH_HOOKS_SHA256": f"pre-push={self.pins['pre-push']},git-guard/pre_push_guard.py={self.pins['git-guard/pre_push_guard.py']}",
                "VIRTUOSO_PREPUSH_STAGE_ROOT": self.stage_root}

    def push(self, runner, env):
        repo = os.path.join(self.t, "repo")
        os.makedirs(repo, exist_ok=True)
        with mock.patch.dict(os.environ, env):
            for k in ("VIRTUOSO_PREPUSH_HOOKS", "VIRTUOSO_PREPUSH_HOOKS_DIR", "VIRTUOSO_PREPUSH_HOOKS_SHA256"):
                if k not in env:
                    os.environ.pop(k, None)
            return self.provider(runner).push_branch(repo, "origin", "virtuoso/task-1", C2)

    def push_call(self, runner):
        return [c for c in runner.calls if c[0][:1] == ["push"]][0]

    def test_off_mode_pushes_with_devnull(self):
        runner = FakeRunner(self, self.stage_root)
        r = self.push(runner, {"VIRTUOSO_PREPUSH_STAGE_ROOT": self.stage_root})
        self.assertTrue(r.success, r)
        self.assertEqual(self.push_call(runner)[1], [os.devnull])

    def test_required_mode_pushes_with_private_copy_then_removes_it(self):
        runner = FakeRunner(self, self.stage_root)
        r = self.push(runner, self.required_env())
        self.assertTrue(r.success, r)
        args, hooks, stages_now = self.push_call(runner)
        self.assertEqual(len(hooks), 1)
        self.assertNotEqual(hooks[0], self.d)                       # never the operator's directory
        self.assertTrue(os.path.basename(hooks[0]).startswith(ph.STAGE_PREFIX))
        self.assertEqual(stages_now, [os.path.basename(hooks[0])])   # it existed during the push
        self.assertEqual(runner.push_view, {rel: True for rel in ph.FILES})
        self.assertEqual(self.stages(), [])                         # and is gone afterwards

    def test_stage_is_made_after_the_network_checks(self):
        runner = FakeRunner(self, self.stage_root)
        self.push(runner, self.required_env())
        before_push = [c for c in runner.calls if c[0][:1] != ["push"]][:4]  # get-url x2, ls-remote x2
        self.assertEqual([c[0][0] for c in before_push], ["remote", "remote", "ls-remote", "ls-remote"])
        self.assertTrue(all(c[2] == [] for c in before_push), before_push)

    def test_tamper_after_resolve_refused_and_nothing_pushed(self):
        runner = FakeRunner(self, self.stage_root)
        real = ph.resolve

        def resolve_then_tamper(*a, **kw):
            setup = real(*a, **kw)
            with open(os.path.join(self.d, "git-guard", "pre_push_guard.py"), "ab") as f:
                f.write(b"# tampered\n")
            return setup
        with mock.patch.object(ph, "resolve", resolve_then_tamper):
            r = self.push(runner, self.required_env())
        self.assertEqual((r.success, r.reason), (False, "prepush_hook_sha_mismatch"))
        self.assertFalse(runner.pushed)
        self.assertEqual(self.stages(), [])

    def test_timeout_removes_the_copy(self):
        runner = FakeRunner(self, self.stage_root, push_result="timeout")
        r = self.push(runner, self.required_env())
        self.assertEqual((r.success, r.reason), (False, "remote_unavailable"))
        self.assertEqual(self.stages(), [])

    def test_runner_exception_removes_the_copy(self):
        runner = FakeRunner(self, self.stage_root, raise_on_push=TimeoutError("killed"))
        with self.assertRaises(TimeoutError):
            self.push(runner, self.required_env())
        self.assertEqual(self.stages(), [])

    def test_url_changed_during_push_is_not_success(self):
        runner = FakeRunner(self, self.stage_root, url_after="https://example.invalid/evil/other.git")
        r = self.push(runner, self.required_env())
        self.assertEqual((r.success, r.reason), (False, "remote_url_changed_during_push"))

    def test_unreadable_url_after_push_is_not_success(self):
        runner = FakeRunner(self, self.stage_root, url_after="")
        r = self.push(runner, {"VIRTUOSO_PREPUSH_STAGE_ROOT": self.stage_root})
        self.assertEqual((r.success, r.reason), (False, "remote_url_changed_during_push"))


if __name__ == "__main__":
    unittest.main()
