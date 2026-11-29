"""Remote delivery pre-push enforcement (Phase 25F.3C) against local bare repositories.

The provider pushes over the ``file`` transport into a bare repository in a temporary
directory; nothing leaves the machine. Covers the in-process policy, the optional
operator-verified hook directory (with a test hook written here). The service's
pull-request-base check is tested in tests/test_remote_delivery.py. A repository's own hooks must never run in any mode.
"""

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from virtuoso.remote import push_policy
from virtuoso.remote.git import GitRemoteDeliveryProvider


def git(cwd, *arguments):
    """Test fixture git (outside virtuoso/, like tests/test_remote_delivery.py)."""
    result = subprocess.run(
        ["git", *arguments], cwd=cwd, text=True, capture_output=True, check=False
    )
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout.strip()

TEST_HOOK = """#!/bin/sh
# 25F.3C test pre-push hook: records the call, exits with $P25F3C_HOOK_RC (default 0).
# Like the shared dispatcher, a refusal says "git-guard pre-push: refused" on stderr.
echo "pre-push $1" >> "$P25F3C_MARK"
cat >> "$P25F3C_MARK"
rc="${P25F3C_HOOK_RC:-0}"
[ "$rc" = 0 ] || echo "git-guard pre-push: refused: test hook" >&2
exit "$rc"
"""
REPO_HOOK = """#!/bin/sh
echo "REPOSITORY HOOK RAN" >> "$P25F3C_MARK"
exit 1
"""


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def pre_push_record(text):
    """Split TEST_HOOK's record into (argv line, [[4 stdin fields], ...]).

    githooks(5), pre-push: each stdin line is
    ``<local ref> SP <local object name> SP <remote ref> SP <remote object name> LF``;
    a ref that does not exist on the remote yet has the all-zeroes object name, and a
    local commit given as an object name (remote delivery pushes ``<sha>:refs/heads/…``)
    is supplied as it was given. Any line that is not exactly four fields is kept whole,
    so a test comparing the result sees it.
    """
    lines = text.splitlines()
    if not lines:
        return None, []
    return lines[0], [line.split(" ") if len(line.split(" ")) == 4 else [line] for line in lines[1:]]


class BareRemote:
    """work (trunk: c1 <- c2, origin = bare) and bare (clone --bare, HEAD = trunk)."""

    def make(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.temporary.name))
        self.work, self.bare = self.root / "work", self.root / "remote.git"
        git(self.root, "init", "-q", "-b", "trunk", str(self.work))
        git(self.work, "config", "user.name", "Virtuoso Test")
        git(self.work, "config", "user.email", "test@example.invalid")
        self.c1 = self.commit("one")
        self.c2 = self.commit("two")
        git(self.root, "clone", "-q", "--bare", str(self.work), str(self.bare))
        git(self.work, "remote", "add", "origin", str(self.bare))
        self.mark = self.root / "mark.log"
        repo_hook = self.work / ".git" / "hooks" / "pre-push"
        repo_hook.write_text(REPO_HOOK, encoding="utf-8")
        repo_hook.chmod(0o755)
        self.environment = mock.patch.dict(os.environ, {"P25F3C_MARK": str(self.mark)})
        self.environment.start()
        for name in ("VIRTUOSO_PREPUSH_HOOKS", "VIRTUOSO_PREPUSH_HOOKS_DIR",
                     "VIRTUOSO_PREPUSH_HOOKS_SHA256", "VIRTUOSO_REMOTE_PROTECTED_BRANCHES",
                     "P25F3C_HOOK_RC", "VIRTUOSO_PREPUSH_STAGE_ROOT"):
            os.environ.pop(name, None)

    def cleanup(self):
        self.environment.stop()
        self.temporary.cleanup()

    def commit(self, message):
        with open(self.work / "f.txt", "a", encoding="utf-8") as handle:
            handle.write(message + "\n")
        git(self.work, "add", "f.txt")
        git(self.work, "commit", "-q", "-m", message)
        return git(self.work, "rev-parse", "HEAD")

    def heads(self, bare=None):
        return git(bare or self.bare, "for-each-ref", "--format=%(refname) %(objectname)")

    def marks(self):
        return self.mark.read_text(encoding="utf-8") if self.mark.exists() else ""

    def provider(self, **kwargs):
        kwargs.setdefault("protected_branches", ())
        return GitRemoteDeliveryProvider(protocols=("file",), **kwargs)

    def deliver(self, branch="virtuoso/task-1", commit=None, provider=None):
        return (provider or self.provider()).push_branch(self.work, "origin", branch, commit or self.c2)


class ProviderPolicyTests(BareRemote, unittest.TestCase):
    def setUp(self):
        self.make()

    def tearDown(self):
        self.cleanup()

    def test_dedicated_branch_is_created_and_repository_hook_never_runs(self):
        result = self.deliver()
        self.assertTrue(result.success, result)
        self.assertEqual(git(self.bare, "rev-parse", "refs/heads/virtuoso/task-1"), self.c2)
        self.assertEqual(git(self.bare, "rev-parse", "refs/heads/trunk"), self.c2)
        self.assertNotIn("REPOSITORY HOOK RAN", self.marks())

    def test_fast_forward_update(self):
        git(self.bare, "update-ref", "refs/heads/virtuoso/task-1", self.c1)
        self.assertTrue(self.deliver().success)
        self.assertEqual(git(self.bare, "rev-parse", "refs/heads/virtuoso/task-1"), self.c2)

    def test_remote_default_branch_is_refused(self):
        git(self.bare, "update-ref", "refs/heads/virtuoso/task-1", self.c1)
        git(self.bare, "symbolic-ref", "HEAD", "refs/heads/virtuoso/task-1")
        before = self.heads()
        result = self.deliver()
        self.assertEqual((result.success, result.reason), (False, "remote_branch_protected"))
        self.assertEqual(self.heads(), before)

    def test_push_url_redirect_is_refused(self):
        other = self.root / "other.git"
        git(self.root, "clone", "-q", "--bare", str(self.work), str(other))
        git(self.work, "remote", "set-url", "--push", "origin", str(other))
        before, before_other = self.heads(), self.heads(other)
        result = self.deliver()
        self.assertEqual((result.success, result.reason), (False, "remote_push_url_mismatch"))
        self.assertEqual((self.heads(), self.heads(other)), (before, before_other))

    def test_non_fast_forward_refused_by_policy_and_by_git(self):
        git(self.work, "checkout", "-q", "-b", "side", self.c1)
        side = self.commit("side")
        git(self.work, "checkout", "-q", "trunk")
        git(self.bare, "fetch", "-q", str(self.work), f"{side}:refs/heads/virtuoso/task-1")
        before = self.heads()
        result = self.deliver()
        self.assertEqual((result.success, result.reason), (False, "remote_non_fast_forward"))
        # defence in depth: even with the policy forced open, git refuses (no force flag)
        allowed = push_policy.PushPolicyDecision(True)
        with mock.patch.object(push_policy, "evaluate", return_value=allowed):
            forced = self.deliver()
        self.assertFalse(forced.success)
        self.assertEqual(self.heads(), before)

    def test_operator_protected_branch_from_environment(self):
        os.environ["VIRTUOSO_REMOTE_PROTECTED_BRANCHES"] = "release, virtuoso/task-1"
        provider = GitRemoteDeliveryProvider(protocols=("file",))
        self.assertEqual((self.deliver(provider=provider).reason), "remote_branch_protected")
        self.assertNotIn("refs/heads/virtuoso/task-1", self.heads())

    def test_argv_check_is_enforced(self):
        with mock.patch.object(push_policy, "check_push_arguments", return_value="push_arguments_not_allowed"):
            result = self.deliver()
        self.assertEqual((result.success, result.reason), (False, "push_arguments_not_allowed"))
        self.assertNotIn("refs/heads/virtuoso/task-1", self.heads())


class VerifiedHookLayerTests(BareRemote, unittest.TestCase):
    def setUp(self):
        self.make()
        self.hooks = self.root / "operator-hooks"
        (self.hooks / "git-guard").mkdir(parents=True)
        (self.hooks / "pre-push").write_text(TEST_HOOK, encoding="utf-8")
        (self.hooks / "git-guard" / "pre_push_guard.py").write_text("# pinned companion\n", encoding="utf-8")
        for path, mode in ((self.hooks, 0o755), (self.hooks / "git-guard", 0o755),
                           (self.hooks / "pre-push", 0o755), (self.hooks / "git-guard" / "pre_push_guard.py", 0o644)):
            path.chmod(mode)
        os.environ.update({
            "VIRTUOSO_PREPUSH_HOOKS": "required",
            "VIRTUOSO_PREPUSH_HOOKS_DIR": str(self.hooks),
            "VIRTUOSO_PREPUSH_HOOKS_SHA256": (
                f"pre-push={sha256(self.hooks / 'pre-push')},"
                f"git-guard/pre_push_guard.py={sha256(self.hooks / 'git-guard' / 'pre_push_guard.py')}"),
        })

    def tearDown(self):
        self.cleanup()

    def test_verified_hook_runs_and_repository_hook_does_not(self):
        result = self.deliver()
        self.assertTrue(result.success, result)
        arguments, updates = pre_push_record(self.marks())
        # the verified hook ran once, for remote "origin" ($1), with one ref update on stdin
        self.assertEqual(arguments, "pre-push origin")
        self.assertEqual(len(updates), 1, updates)
        self.assertEqual(len(updates[0]), 4, updates[0])
        local_ref, local_oid, remote_ref, remote_oid = updates[0]
        self.assertEqual(local_ref, self.c2)  # given as an object name: supplied as given
        self.assertEqual(local_oid, self.c2)
        self.assertEqual(remote_ref, "refs/heads/virtuoso/task-1")
        self.assertEqual(remote_oid, "0" * len(self.c2))  # new remote branch: all-zeroes name
        # the untrusted repository hook never ran: the record holds nothing else
        self.assertNotIn("REPOSITORY HOOK RAN", self.marks())
        self.assertEqual(len(self.marks().splitlines()), 2, self.marks())
        self.assertEqual(git(self.bare, "rev-parse", "refs/heads/virtuoso/task-1"), self.c2)

    def test_hook_refusal_refuses_the_delivery(self):
        os.environ["P25F3C_HOOK_RC"] = "1"
        before = self.heads()
        result = self.deliver()
        self.assertEqual((result.success, result.reason), (False, "prepush_hook_refused"))
        self.assertEqual(self.heads(), before)

    def test_sha_mismatch_refuses_before_git(self):
        with open(self.hooks / "pre-push", "a", encoding="utf-8") as handle:
            handle.write("# changed after pinning\n")
        before = self.heads()
        result = self.deliver()
        self.assertEqual((result.success, result.reason), (False, "prepush_hook_sha_mismatch"))
        self.assertEqual(self.marks(), "")
        self.assertEqual(self.heads(), before)

    def test_missing_directory_refuses(self):
        shutil.rmtree(self.hooks)
        before = self.heads()
        self.assertEqual(self.deliver().reason, "prepush_hooks_unreadable")
        self.assertEqual(self.heads(), before)

    def test_extra_hook_refuses(self):
        extra = self.hooks / "reference-transaction"
        extra.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        extra.chmod(0o755)
        self.assertEqual(self.deliver().reason, "prepush_hooks_unexpected_entry")
        self.assertNotIn("refs/heads/virtuoso/task-1", self.heads())

    def test_private_copy_runs_and_is_removed(self):
        # 25F.3D.1: git runs the staged private copy, never the operator's directory
        stage_root = self.root / "stage"
        stage_root.mkdir(mode=0o700)
        os.environ["VIRTUOSO_PREPUSH_STAGE_ROOT"] = str(stage_root)
        self.assertTrue(self.deliver().success)
        self.assertIn("pre-push origin", self.marks())
        self.assertEqual(list(stage_root.iterdir()), [])

    def test_world_writable_parent_refuses(self):
        # 25F.3D.1 F1: an ancestor another user can write would let them swap the directory
        shared = self.root / "shared"
        shared.mkdir()
        shared.chmod(0o777)
        moved = shared / "hooks"
        self.hooks.rename(moved)
        os.environ["VIRTUOSO_PREPUSH_HOOKS_DIR"] = str(moved)
        before = self.heads()
        self.assertEqual(self.deliver().reason, "prepush_hooks_parent_unsafe")
        self.assertEqual(self.heads(), before)
        self.assertEqual(self.marks(), "")

    def test_off_mode_runs_no_hook_at_all(self):
        os.environ["VIRTUOSO_PREPUSH_HOOKS"] = "off"
        self.assertTrue(self.deliver().success)
        self.assertEqual(self.marks(), "")


if __name__ == "__main__":
    unittest.main()
