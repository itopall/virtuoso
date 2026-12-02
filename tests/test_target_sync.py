"""GitTargetSync against real temporary repositories (#88 P2-1).

A bare repository stands in for the remote; it fetches the "upstream"
commits from a second clone, so fetch, fast-forward, dirty tree and divergence run on
real git without network access (``file`` transport only).
"""

import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.configuration import Settings
from virtuoso.core.authorization import (
    AuthorizationDenied,
    AuthorizationService,
    Capability,
    Principal,
    PrincipalSource,
    PrincipalType,
)
from virtuoso.core.remote_delivery_service import REMOTE_DELIVERY_EVENTS, RemoteDeliveryError
from virtuoso.core.task_service import CoordinationService
from virtuoso.remote.git import GitRemoteDeliveryProvider
from virtuoso.storage.authorization_policy import bootstrap_authorization_policy
from virtuoso.storage.project_store import ProjectStore
from virtuoso.vcs.target_sync import GitTargetSync, TargetSyncError


def git(cwd, *arguments):
    result = subprocess.run(
        ["git", *arguments], cwd=cwd, text=True, capture_output=True, check=False
    )
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout.strip()


def identity(path):
    git(path, "config", "user.name", "Virtuoso Test")
    git(path, "config", "user.email", "test@example.invalid")


def commit(path, name, text):
    (path / name).write_text(text, encoding="utf-8")
    git(path, "add", name)
    git(path, "commit", "-q", "-m", f"change {name}")
    return git(path, "rev-parse", "HEAD")


class TargetSyncTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.local = root / "canonical"
        self.local.mkdir()
        git(self.local, "init", "-q", "-b", "master")
        identity(self.local)
        self.base = commit(self.local, "readme.txt", "base\n")
        self.bare = root / "remote.git"
        git(root, "clone", "-q", "--bare", str(self.local), str(self.bare))
        git(self.local, "remote", "add", "origin", str(self.bare))
        self.upstream = root / "upstream"
        git(root, "clone", "-q", str(self.bare), str(self.upstream))
        identity(self.upstream)
        self.sync = GitTargetSync(protocols=("file",), timeout_seconds=30)

    def tearDown(self):
        self.temporary.cleanup()

    def advance_remote(self, name="upstream.txt", text="upstream\n"):
        # The bare "remote" pulls the upstream commit in itself (fetch), so no
        # test pushes anywhere.
        head = commit(self.upstream, name, text)
        git(self.bare, "fetch", "-q", str(self.upstream), "master:master")
        return head

    def head(self):
        return git(self.local, "rev-parse", "HEAD")

    def test_synchronized_branch_needs_nothing(self):
        state = self.sync.inspect(self.local, "origin")
        self.assertEqual((state.branch, state.relation, state.clean), ("master", "synchronized", True))
        self.assertEqual(state.local_head, self.base)
        self.assertFalse(state.can_fast_forward)
        self.assertFalse(state.to_dict()["can_fast_forward"])

    def test_behind_branch_fast_forwards_and_updates_the_tree(self):
        remote = self.advance_remote()
        state = self.sync.inspect(self.local, "origin")
        self.assertEqual((state.relation, state.remote_head), ("behind", remote))
        self.assertTrue(state.can_fast_forward)
        self.assertEqual(self.head(), self.base)  # inspect leaves the branch alone
        done = self.sync.fast_forward(
            self.local, "origin", expected_local_head=self.base, expected_remote_head=remote,
        )
        self.assertTrue(done.changed)
        self.assertEqual((done.relation, done.local_head), ("synchronized", remote))
        self.assertEqual(self.head(), remote)
        self.assertEqual((self.local / "upstream.txt").read_text(encoding="utf-8"), "upstream\n")
        self.assertEqual(git(self.local, "status", "--porcelain"), "")

    def test_dirty_tree_is_refused(self):
        remote = self.advance_remote()
        (self.local / "scratch.txt").write_text("untracked\n", encoding="utf-8")
        state = self.sync.inspect(self.local, "origin")
        self.assertFalse(state.clean)
        self.assertFalse(state.can_fast_forward)
        with self.assertRaises(TargetSyncError) as caught:
            self.sync.fast_forward(
                self.local, "origin", expected_local_head=self.base, expected_remote_head=remote,
            )
        self.assertEqual(caught.exception.reason, "target_sync_worktree_dirty")
        self.assertEqual(self.head(), self.base)

    def test_diverged_history_is_refused(self):
        remote = self.advance_remote()
        local = commit(self.local, "local.txt", "local\n")
        state = self.sync.inspect(self.local, "origin")
        self.assertEqual(state.relation, "diverged")
        self.assertFalse(state.can_fast_forward)
        with self.assertRaises(TargetSyncError) as caught:
            self.sync.fast_forward(
                self.local, "origin", expected_local_head=local, expected_remote_head=remote,
            )
        self.assertEqual(caught.exception.reason, "target_sync_diverged")
        self.assertEqual(self.head(), local)

    def test_local_ahead_is_left_unchanged(self):
        local = commit(self.local, "local.txt", "local\n")
        state = self.sync.inspect(self.local, "origin")
        self.assertEqual(state.relation, "local_ahead")
        done = self.sync.fast_forward(
            self.local, "origin", expected_local_head=local, expected_remote_head=self.base,
        )
        self.assertFalse(done.changed)
        self.assertEqual(self.head(), local)

    def test_moved_heads_are_refused(self):
        first = self.advance_remote()
        second = self.advance_remote("second.txt", "second\n")
        with self.assertRaises(TargetSyncError) as caught:
            self.sync.fast_forward(
                self.local, "origin", expected_local_head=self.base, expected_remote_head=first,
            )
        self.assertEqual(caught.exception.reason, "target_sync_remote_head_changed")
        with self.assertRaises(TargetSyncError) as caught:
            self.sync.fast_forward(
                self.local, "origin", expected_local_head="f" * 40, expected_remote_head=second,
            )
        self.assertEqual(caught.exception.reason, "target_sync_local_head_changed")
        with self.assertRaises(TargetSyncError) as caught:
            self.sync.fast_forward(
                self.local, "origin", expected_local_head="HEAD", expected_remote_head=second,
            )
        self.assertEqual(caught.exception.reason, "target_sync_expected_head_invalid")
        self.assertEqual(self.head(), self.base)

    def test_detached_head_missing_branch_and_bad_remote(self):
        git(self.local, "checkout", "-q", "--detach")
        with self.assertRaises(TargetSyncError) as caught:
            self.sync.inspect(self.local, "origin")
        self.assertEqual(caught.exception.reason, "target_sync_detached_head")
        git(self.local, "checkout", "-q", "-b", "only-local")
        with self.assertRaises(TargetSyncError) as caught:
            self.sync.inspect(self.local, "origin")
        self.assertIn(caught.exception.reason, {
            "target_sync_remote_branch_missing", "target_sync_fetch_failed",
        })
        with self.assertRaises(ValueError):
            self.sync.inspect(self.local, "-bad")
        blocked = GitTargetSync(timeout_seconds=30)  # https/ssh only: file transport refused
        with self.assertRaises(TargetSyncError):
            blocked.inspect(self.local, "origin")

    def test_busy_repository_lock_is_refused(self):
        remote = self.advance_remote()
        lock = self.local / ".git" / "virtuoso-worktrees.lock"
        lock.write_text(json.dumps({
            "owner": "publish:other", "pid": os.getpid(),
            "timestamp": datetime.now(timezone.utc).isoformat(), "token": "x",
        }), encoding="utf-8")
        self.sync.lock_timeout_seconds = 0.2
        with self.assertRaises(TargetSyncError) as caught:
            self.sync.fast_forward(
                self.local, "origin", expected_local_head=self.base, expected_remote_head=remote,
            )
        self.assertEqual(caught.exception.reason, "target_sync_repository_busy")
        self.assertEqual(self.head(), self.base)

    def test_fetch_error_classification(self):
        def result(stderr="", error_type=None):
            return SimpleNamespace(stderr=stderr, error_type=error_type)

        classify = GitTargetSync._fetch_error
        self.assertEqual(classify(result(error_type="timeout")), "target_sync_remote_unavailable")
        self.assertEqual(classify(result("fatal: Authentication failed")), "target_sync_remote_auth_unavailable")
        self.assertEqual(classify(result("fatal: couldn't find remote ref refs/heads/x")),
                         "target_sync_remote_branch_missing")
        self.assertEqual(classify(result("ERROR: Permission to x denied")), "target_sync_remote_permission_denied")
        self.assertEqual(classify(result("weird")), "target_sync_fetch_failed")


class TargetSyncEndpointTests(unittest.TestCase):
    """CoordinationService and the web routes on a real project repository."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.projects = root / "projects"
        self.project = ProjectStore.from_name(self.projects, "real")
        self.project.initialize()
        self.local = self.project.project_path
        (self.local / ".gitignore").write_text(".ai/\n", encoding="utf-8")
        git(self.local, "init", "-q", "-b", "master")
        identity(self.local)
        git(self.local, "add", ".gitignore")
        git(self.local, "commit", "-q", "-m", "base")
        self.base = git(self.local, "rev-parse", "HEAD")
        self.assertEqual(git(self.local, "status", "--porcelain"), "")
        self.bare = root / "remote.git"
        git(root, "clone", "-q", "--bare", str(self.local), str(self.bare))
        git(self.local, "remote", "add", "origin", str(self.bare))
        self.upstream = root / "upstream"
        git(root, "clone", "-q", str(self.bare), str(self.upstream))
        identity(self.upstream)
        self.coord = self.coordination(enabled=True)
        self.operator = Principal(
            "operator:local", PrincipalType.OPERATOR, "Local Operator", PrincipalSource.WEB, True,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def coordination(self, *, enabled):
        policy = bootstrap_authorization_policy(web_principal_id="operator:local", telegram_user_id=0)
        return CoordinationService(
            repository_root=Path(self.temporary.name),
            projects_root=self.projects,
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
            authorization=AuthorizationService(policy),
            remote_delivery_enabled=enabled,
            allowed_remotes=("origin",),
            default_remote="origin",
            remote_git_provider=GitRemoteDeliveryProvider(protocols=("file",)),
        )

    def client(self):
        from fastapi.testclient import TestClient
        from web_legacy_fixture import legacy_create_app

        settings = Settings(
            repository_root=Path(self.temporary.name),
            projects_root=self.projects,
            agent_config=default_agent_config_path(),
            plugin_root=Path(self.temporary.name) / "plugins",
            web_principal="operator:local",
        )
        return TestClient(legacy_create_app(settings=settings, service=self.coord))

    def advance_remote(self, name="upstream.txt"):
        head = commit(self.upstream, name, f"{name}\n")
        git(self.bare, "fetch", "-q", str(self.upstream), "master:master")
        return head

    def test_preview_and_fast_forward_through_the_web_routes(self):
        remote = self.advance_remote()
        client = self.client()
        preview = client.post("/projects/real/sync-target/preview")
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json(), {
            "branch": "master", "remote_name": "origin", "local_head": self.base,
            "remote_head": remote, "relation": "behind", "clean": True,
            "changed": False, "can_fast_forward": True,
        })
        self.assertEqual(git(self.local, "rev-parse", "HEAD"), self.base)

        form = {"confirm": "fast_forward_target", "expected_local_head": self.base,
                "expected_remote_head": remote}
        wrong = client.post("/projects/real/sync-target", data={**form, "confirm": "yes"})
        self.assertEqual(wrong.status_code, 400)
        stale = client.post("/projects/real/sync-target", data={**form, "expected_remote_head": "e" * 40})
        self.assertEqual(stale.status_code, 409)
        self.assertIn("target_sync_remote_head_changed", stale.text)

        done = client.post("/projects/real/sync-target", data=form)
        self.assertEqual(done.status_code, 200, done.text)
        self.assertTrue(done.json()["changed"])
        self.assertEqual(git(self.local, "rev-parse", "HEAD"), remote)
        self.assertIn("remote.target_synced", REMOTE_DELIVERY_EVENTS)
        records = [item.read_text(encoding="utf-8") for item in self.project.ai_dir.rglob("*.json")]
        self.assertTrue(any("remote.target_synced" in text for text in records))

    def test_diverged_history_is_refused_with_409(self):
        remote = self.advance_remote()
        local = commit(self.local, "local.txt", "local\n")
        client = self.client()
        preview = client.post("/projects/real/sync-target/preview").json()
        self.assertEqual((preview["relation"], preview["can_fast_forward"]), ("diverged", False))
        refused = client.post("/projects/real/sync-target", data={
            "confirm": "fast_forward_target", "expected_local_head": local,
            "expected_remote_head": remote,
        })
        self.assertEqual(refused.status_code, 409)
        self.assertIn("target_sync_diverged", refused.text)
        self.assertEqual(git(self.local, "rev-parse", "HEAD"), local)

    def test_service_guards(self):
        agent = Principal("agent:x", PrincipalType.AGENT, "Agent", PrincipalSource.AGENT, True)
        with self.assertRaises(RemoteDeliveryError) as caught:
            self.coord.inspect_target_sync("real", principal=agent)
        self.assertEqual(str(caught.exception), "remote_mutation_requires_human_operator")
        stranger = Principal("operator:other", PrincipalType.OPERATOR, "Other", PrincipalSource.WEB, True)
        with self.assertRaises(AuthorizationDenied):
            self.coord.sync_target("real", principal=stranger, expected_local_head=self.base,
                                   expected_remote_head=self.base)
        disabled = self.coordination(enabled=False)
        with self.assertRaises(RemoteDeliveryError) as caught:
            disabled.inspect_target_sync("real", principal=self.operator)
        self.assertEqual(str(caught.exception), "remote_delivery_disabled")
        with self.assertRaises(RemoteDeliveryError) as caught:
            self.coord.inspect_target_sync("real", principal=self.operator, remote_name="upstream")
        self.assertEqual(str(caught.exception), "remote_not_allowed")
        policy = bootstrap_authorization_policy(web_principal_id="operator:local")
        self.assertIn(Capability.PROJECT_TARGET_SYNC, policy.capabilities_for("operator:local"))
        state = self.coord.sync_target("real", principal=self.operator,
                                       expected_local_head=self.base, expected_remote_head=self.base)
        self.assertFalse(state.changed)
        with self.assertRaises(RemoteDeliveryError) as caught:
            self.coord.sync_target("real", principal=self.operator,
                                   expected_local_head="bad", expected_remote_head=self.base)
        self.assertEqual(str(caught.exception), "target_sync_expected_head_invalid")


if __name__ == "__main__":
    unittest.main()
