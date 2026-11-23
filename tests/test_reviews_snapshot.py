import json
import asyncio
import subprocess
import sys
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.authorization import (
    AuthorizationService,
    Capability,
    Principal,
    StaticAuthorizationPolicy,
)
from virtuoso.core.models import ExecutionResult, ReviewStatus, TaskStatus
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.validation import ValidationPipeline, ValidationProfile
from virtuoso.configuration import Settings
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.gateways.telegram import (
    accept_review as telegram_accept,
    review_task as telegram_review,
    snapshot_task as telegram_snapshot,
)
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.review_store import InvalidReviewTransition, ReviewStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.storage.authorization_policy import bootstrap_authorization_policy
from virtuoso.vcs.worktree import GitWorktreeManager


def git(cwd, *args):
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


class WritingAdapter:
    def __init__(self):
        self.paths = []

    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        path = Path(execution_path)
        self.paths.append(path)
        (path / f"attempt-{len(self.paths)}.txt").write_text("review me\n")
        cache = path / "__pycache__"
        cache.mkdir()
        (cache / "runtime.cpython-310.pyc").write_bytes(b"runtime")
        return ExecutionResult(True, "writer", 0, stdout="done")


class ReadOnlyAdapter:
    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        return ExecutionResult(True, "reader", 0, stdout="inspected")


class ReviewSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        (self.project.project_path / ".gitignore").write_text(".ai/\n")
        (self.project.project_path / "tracked.txt").write_text("original\n")
        (self.project.project_path / "delete.txt").write_text("delete\n")
        git(self.project.project_path, "init")
        git(self.project.project_path, "config", "user.name", "Virtuoso Test")
        git(self.project.project_path, "config", "user.email", "virtuoso@example.invalid")
        git(self.project.project_path, "add", ".")
        git(self.project.project_path, "commit", "-m", "initial")
        self.main_head = git(self.project.project_path, "rev-parse", "HEAD")
        self.manager = GitWorktreeManager(
            self.projects, self.projects / ".virtuoso" / "worktrees"
        )
        profile_path = self.root / "validation.json"
        profile_path.write_text(json.dumps({"profiles": {"default": {"checks": [
            {"name": "pass", "command": [sys.executable, "-c", "print('validated')"], "timeout_seconds": 5, "required": True, "working_directory": "task_workspace"}
        ]}}}))
        definition = AgentDefinition("writer", "tests.fakes:FakeAdapter", "Writer", True, "fake", 5)
        registry = AgentRegistry([definition], default_agent="writer")
        self.adapter = WritingAdapter()
        registry.register_instance(definition, self.adapter)
        self.service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
            workspace_mode="worktree",
            workspace_manager=self.manager,
            validation_pipeline=ValidationPipeline(
                ValidationProfile.from_file(profile_path), self.manager
            ),
            event_outbox_retry_seconds=0,
            max_diff_bytes=600,
        )
        self.principal = Principal.local_operator()

    def tearDown(self):
        self.temp.cleanup()

    def execute(self):
        submission = self.service.submit_task("change", project_name="demo")
        outcome = self.service.execute_task("demo", submission.task_id)
        self.assertTrue(outcome.success)
        return submission, self.service.get_task("demo", submission.task_id)

    @staticmethod
    def endpoint(app, path, method="GET"):
        for route in app.routes:
            if route.path == path and method in getattr(route, "methods", set()):
                return route.endpoint
        raise AssertionError(path)

    def test_accept_requires_snapshot_is_idempotent_and_main_is_immutable(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        review = detail.reviews[0]
        self.assertEqual(review.status, ReviewStatus.PENDING)
        with self.assertRaises(InvalidReviewTransition):
            self.service.review_task(
                "demo", submission.task_id, "accepted",
                principal=self.principal,
            )

        first = self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.principal
        )
        second = self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.principal
        )
        accepted = self.service.review_task(
            "demo", submission.task_id, "accepted", principal=self.principal
        )
        accepted_again = self.service.review_task(
            "demo", submission.task_id, "accepted", principal=self.principal
        )

        self.assertTrue(first.created)
        self.assertFalse(second.created)
        self.assertEqual(first.commit, second.commit)
        self.assertEqual(accepted.status, ReviewStatus.ACCEPTED)
        self.assertEqual(accepted_again.event_id, accepted.event_id)
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.main_head)
        self.assertEqual(git(self.adapter.paths[0], "rev-parse", "HEAD"), first.commit)
        records, _ = OutboxStore(self.project).scan()
        accepted_events = [item for item in records if item.event_name == "review.accepted"]
        self.assertEqual(len(accepted_events), 1)
        self.assertEqual(accepted_events[0].delivery_status, "delivered")
        audit = [item for item in read_audit_log(self.project.log_path) if item.get("event_id") == accepted.event_id]
        self.assertEqual(len(audit), 1)

    def test_read_only_no_change_workspace_uses_head_as_immutable_snapshot(self):
        definition = AgentDefinition(
            "reader", "tests.fakes:FakeAdapter", "Reader", True, "fake", 5,
            capabilities=(AgentTaskCapability.ARCHITECTURE_ANALYZE,),
        )
        registry = AgentRegistry([definition], default_agent="reader")
        registry.register_instance(definition, ReadOnlyAdapter())
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
            workspace_mode="worktree",
            workspace_manager=self.manager,
            validation_pipeline=self.service.validation_pipeline,
            event_outbox_retry_seconds=0,
        )
        submission = service.submit_task(
            "inspect only",
            project_name="demo",
            required_capabilities=[AgentTaskCapability.ARCHITECTURE_ANALYZE],
        )
        outcome = service.execute_task("demo", submission.task_id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        detail = service.get_task("demo", submission.task_id)
        workspace = detail.workspaces[-1]
        self.assertEqual(workspace.changed_files, [])

        snapshot = service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.principal
        )

        updated = service.get_task("demo", submission.task_id)
        self.assertFalse(snapshot.created)
        self.assertEqual(snapshot.commit, self.main_head)
        self.assertEqual(updated.workspaces[-1].snapshot_commit, self.main_head)
        self.assertEqual(updated.reviews[-1].snapshot_commit, self.main_head)

    def test_required_validation_failure_blocks_accept_but_allows_rework_and_reject(self):
        failed_path = self.root / "failed-validation.json"
        failed_path.write_text(json.dumps({"profiles": {"default": {"checks": [
            {"name": "fail", "command": [sys.executable, "-c", "raise SystemExit(2)"], "timeout_seconds": 5, "required": True, "working_directory": "task_workspace"}
        ]}}}))
        self.service.validation_pipeline = ValidationPipeline(
            ValidationProfile.from_file(failed_path), self.manager
        )
        first, detail = self.execute()
        self.assertEqual(detail.validations[0].status.value, "failed")
        with self.assertRaises(InvalidReviewTransition):
            self.service.review_task(
                "demo", first.task_id, "accepted", principal=self.principal
            )
        rework = self.service.review_task(
            "demo", first.task_id, "rework_requested",
            principal=self.principal, reason="Fix failing test"
        )
        self.assertEqual(rework.status, ReviewStatus.REWORK_REQUESTED)

        second, detail = self.execute()
        self.assertEqual(detail.validations[0].status.value, "failed")
        rejected = self.service.review_task(
            "demo", second.task_id, "rejected",
            principal=self.principal, reason="Validation failed"
        )
        self.assertEqual(rejected.status, ReviewStatus.REJECTED)

    def test_zero_check_validation_is_visible_and_blocks_snapshot_and_publish(self):
        self.service.validation_pipeline = ValidationPipeline(
            ValidationProfile("empty", []), self.manager
        )

        submission, detail = self.execute()
        workspace = detail.workspaces[-1]
        validation = detail.validations[-1]
        review = detail.reviews[-1]

        self.assertEqual(validation.status.value, "not_configured")
        self.assertEqual(validation.checks, [])
        self.assertIn("no executable checks", validation.summary)
        self.assertEqual(review.status, ReviewStatus.PENDING)
        self.assertEqual(review.validation_id, validation.validation_id)
        self.assertEqual(review.validation_summary, validation.summary)
        self.assertEqual(workspace.changed_files, ["attempt-1.txt"])
        with self.assertRaisesRegex(InvalidReviewTransition, "Validation has not passed"):
            self.service.snapshot_workspace(
                "demo", workspace.workspace_id, principal=self.principal
            )
        with self.assertRaises(InvalidReviewTransition):
            self.service.review_task(
                "demo", submission.task_id, "accepted", principal=self.principal
            )
        self.assertEqual(self.service.get_task("demo", submission.task_id).publishes, [])

    def test_review_diff_and_snapshot_exclude_generated_artifacts(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[-1]

        diff = self.service.inspect_workspace_diff("demo", workspace.workspace_id)
        snapshot = self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.principal
        )
        committed = git(
            self.manager.workspace_path(workspace),
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            snapshot.commit,
        )

        self.assertEqual(diff.changed_files, ["attempt-1.txt"])
        self.assertNotIn("__pycache__", diff.patch)
        self.assertEqual(committed.splitlines(), ["attempt-1.txt"])
        refreshed = self.service.get_task("demo", submission.task_id)
        self.assertEqual(refreshed.workspaces[-1].changed_files, ["attempt-1.txt"])
        self.assertEqual(refreshed.validations[-1].checks[0].name, "pass")

    def test_two_same_repository_snapshots_are_serialized_and_main_stays_unchanged(self):
        first, first_detail = self.execute()
        second, second_detail = self.execute()
        workspaces = [first_detail.workspaces[0], second_detail.workspaces[0]]
        results, errors = [], []

        def snapshot(workspace):
            try:
                results.append(
                    self.service.snapshot_workspace(
                        "demo", workspace.workspace_id,
                        principal=self.principal,
                    )
                )
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=snapshot, args=(item,)) for item in workspaces]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(errors)
        self.assertEqual(len(results), 2)
        self.assertEqual(len({item.commit for item in results}), 2)
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.main_head)

    def test_missing_review_outbox_is_rebuilt_and_audit_remains_deduplicated(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.principal
        )
        review = self.service.review_task(
            "demo", submission.task_id, "accepted", principal=self.principal
        )
        path = self.project.ai_dir / "outbox" / f"{review.event_id}.json"
        path.unlink()

        summaries = self.service.reconcile_events("demo", force=True)

        self.assertEqual(summaries[0][1].rebuilt, 1)
        self.assertEqual(OutboxStore(self.project).get(review.event_id).delivery_status, "delivered")
        audit = [item for item in read_audit_log(self.project.log_path) if item.get("event_id") == review.event_id]
        self.assertEqual(len(audit), 1)

    def test_concurrent_same_review_decision_has_one_authoritative_event(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.principal
        )
        reviews, errors = [], []

        def accept():
            try:
                reviews.append(
                    self.service.review_task(
                        "demo", submission.task_id, "accepted",
                        principal=self.principal,
                    )
                )
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=accept) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(errors)
        self.assertEqual(len({item.event_id for item in reviews}), 1)
        events, _ = OutboxStore(self.project).scan()
        accepted = [item for item in events if item.event_name == "review.accepted"]
        self.assertEqual(len(accepted), 1)

    def test_concurrent_conflicting_review_decisions_have_one_authoritative_event(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.principal
        )
        barrier = threading.Barrier(2)
        reviews, errors = [], []

        def decide(decision, reason=None):
            try:
                barrier.wait(timeout=5)
                reviews.append(
                    self.service.review_task(
                        "demo",
                        submission.task_id,
                        decision,
                        principal=self.principal,
                        reason=reason,
                    )
                )
            except Exception as error:
                errors.append(error)

        threads = [
            threading.Thread(target=decide, args=("accepted",)),
            threading.Thread(
                target=decide,
                args=("rework_requested", "Needs a targeted correction"),
            ),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(reviews), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], InvalidReviewTransition)
        terminal, issues = ReviewStore(self.project).scan(submission.task_id)
        self.assertFalse(issues)
        self.assertEqual(len(terminal), 1)
        self.assertIn(
            terminal[0].status,
            {ReviewStatus.ACCEPTED, ReviewStatus.REWORK_REQUESTED},
        )
        events, outbox_issues = OutboxStore(self.project).scan()
        self.assertFalse(outbox_issues)
        decisions = [
            item
            for item in events
            if item.event_name in {"review.accepted", "review.rework_requested"}
        ]
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].event_id, terminal[0].event_id)

    def test_validation_stale_blocks_snapshot_and_accept(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        path = self.manager.workspace_path(workspace)
        (path / "after-validation.txt").write_text("stale\n")
        with self.assertRaisesRegex(InvalidReviewTransition, "validation_stale"):
            self.service.snapshot_workspace(
                "demo", workspace.workspace_id, principal=self.principal
            )
        with self.assertRaises(InvalidReviewTransition):
            self.service.review_task(
                "demo", submission.task_id, "accepted",
                principal=self.principal,
            )

    def test_file_mode_change_makes_validation_stale(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        source = (
            self.manager.workspace_path(workspace)
            / f"attempt-{workspace.attempt}.txt"
        )
        source.chmod(source.stat().st_mode | stat.S_IXUSR)
        with self.assertRaisesRegex(InvalidReviewTransition, "validation_stale"):
            self.service.snapshot_workspace(
                "demo", workspace.workspace_id, principal=self.principal
            )

    def test_rework_creates_new_workspace_and_preserves_history_feedback(self):
        submission, first = self.execute()
        first_workspace = first.workspaces[0]
        decided = self.service.review_task(
            "demo", submission.task_id, "rework_requested",
            principal=self.principal, reason="Add coverage"
        )
        self.assertEqual(decided.status, ReviewStatus.REWORK_REQUESTED)
        state = TaskStore(self.project).get_task(submission.task_id).state
        self.assertEqual(state.status, TaskStatus.QUEUED)
        self.assertEqual(state.rework_count, 1)
        self.assertEqual(state.review_feedback, "Add coverage")

        outcome = self.service.execute_task("demo", submission.task_id)
        self.assertTrue(outcome.success)
        details = self.service.get_task("demo", submission.task_id)
        self.assertEqual(len(details.workspaces), 2)
        self.assertEqual(len(details.reviews), 2)
        self.assertEqual(len(details.validations), 2)
        self.assertTrue(self.manager.workspace_path(first_workspace).exists())
        self.assertNotEqual(self.adapter.paths[0], self.adapter.paths[1])

    def test_reject_preserves_workspace_and_does_not_requeue(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        rejected = self.service.review_task(
            "demo", submission.task_id, "rejected",
            principal=self.principal, reason="Wrong behavior"
        )
        self.assertEqual(rejected.status, ReviewStatus.REJECTED)
        self.assertEqual(TaskStore(self.project).get_task(submission.task_id).state.status, TaskStatus.SUCCEEDED)
        self.assertTrue(self.manager.workspace_path(workspace).exists())
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.main_head)

    def test_diff_is_bounded_and_binary_is_metadata_only(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        path = self.manager.workspace_path(workspace)
        (path / "tracked.txt").write_text("changed\n")
        (path / "delete.txt").unlink()
        (path / "large.txt").write_text("x" * 2000)
        (path / "binary.bin").write_bytes(b"\x00\x01secret-binary")
        workspace = self.manager.complete_workspace(self.project, submission.task_id, workspace.workspace_id)
        diff = self.service.inspect_workspace_diff("demo", workspace.workspace_id)
        self.assertTrue(diff.truncated)
        self.assertLessEqual(len(diff.patch.encode()), 603)
        self.assertNotIn("secret-binary", diff.patch)

    def test_corrupt_review_is_visible_and_not_repaired(self):
        submission, _ = self.execute()
        root = self.project.tasks_dir / submission.task_id / "reviews"
        path = root / ("review_" + "a" * 32 + ".json")
        path.write_text("{broken")
        original = path.read_text()
        issues = self.service.list_issues()
        self.assertTrue(any(item["record_type"] == "review_state" for item in issues))
        self.assertEqual(path.read_text(), original)

    def test_web_diff_snapshot_accept_and_escaped_review_visibility(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
        )
        app = create_app(settings=settings, service=self.service)
        diff = self.endpoint(
            app, "/workspaces/{project}/{workspace_id}/diff"
        )("demo", workspace.workspace_id)
        self.assertNotIn("<script>", diff)
        snap = self.endpoint(
            app, "/workspaces/{project}/{workspace_id}/snapshot", "POST"
        )("demo", workspace.workspace_id)
        self.assertTrue(snap["created"])
        accepted = self.endpoint(
            app, "/tasks/{project}/{task_id}/accept", "POST"
        )("demo", submission.task_id)
        self.assertEqual(accepted["status"], "accepted")
        payload = self.endpoint(app, "/tasks/{project}/{task_id}")(
            "demo", submission.task_id
        )
        self.assertTrue(payload["publish_proposal_available"])
        self.assertFalse(payload["publish_ready"])
        self.assertEqual(payload["workspace"]["changed_files"], ["attempt-1.txt"])
        self.assertEqual(payload["validation"]["checks"][0]["name"], "pass")
        dashboard = self.endpoint(app, "/")()
        self.assertIn("accepted", dashboard)
        self.assertIn(snap["commit"][:12], dashboard)
        self.assertIn("pass=passed", dashboard)
        self.assertIn("generated runtime artifacts excluded", dashboard)

    def test_telegram_review_snapshot_accept_authorized_without_network(self):
        submission, _ = self.execute()
        self.service.authorization = AuthorizationService(
            bootstrap_authorization_policy(
                web_principal_id="operator:local", telegram_user_id=42
            )
        )
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
            telegram_token="123456:fake-token",
            allowed_user_id=42,
        )
        replies = []

        class Message:
            async def reply_text(self, text):
                replies.append(text)

        application = SimpleNamespace(
            bot_data={"settings": settings, "coordination": self.service}
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42), message=Message()
        )
        context = SimpleNamespace(application=application, args=[submission.task_id])
        asyncio.run(telegram_review(update, context))
        self.assertIn("Review: pending", replies[-1])
        asyncio.run(telegram_snapshot(update, context))
        self.assertIn("Snapshot:", replies[-1])
        asyncio.run(telegram_accept(update, context))
        self.assertIn("accepted", replies[-1])

        count = len(replies)
        unauthorized = SimpleNamespace(
            effective_user=SimpleNamespace(id=99), message=Message()
        )
        asyncio.run(telegram_review(unauthorized, context))
        self.assertEqual(len(replies), count)

    def test_workspace_diff_json_contract_html_compat_truncation_and_authz(self):
        _, detail = self.execute()
        workspace = detail.workspaces[0]
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
        )
        app = create_app(settings=settings, service=self.service)
        client = TestClient(app)

        # 1. JSON endpoint returns canonical WorkspaceDiff schema
        res_json = client.get(f"/workspaces/demo/{workspace.workspace_id}/diff.json")
        self.assertEqual(res_json.status_code, 200, res_json.text)
        payload = res_json.json()
        self.assertEqual(payload["workspace_id"], workspace.workspace_id)
        self.assertEqual(payload["changed_files"], ["attempt-1.txt"])
        self.assertFalse(payload["truncated"])
        self.assertGreater(payload["byte_count"], 0)
        self.assertIn("attempt-1.txt", payload["patch"])

        # 2. Existing HTML /diff route stays backward compatible
        res_html = client.get(f"/workspaces/demo/{workspace.workspace_id}/diff")
        self.assertEqual(res_html.status_code, 200)
        self.assertIn("text/html", res_html.headers.get("content-type", ""))
        self.assertTrue(res_html.text.startswith("<!doctype html>"))
        self.assertIn("<pre>", res_html.text)

        # 3. Truncation posture matches HTML /diff identically
        orig_limit = self.service.max_diff_bytes
        self.service.max_diff_bytes = 16
        try:
            res_trunc_json = client.get(f"/workspaces/demo/{workspace.workspace_id}/diff.json")
            res_trunc_html = client.get(f"/workspaces/demo/{workspace.workspace_id}/diff")
        finally:
            self.service.max_diff_bytes = orig_limit
        self.assertEqual(res_trunc_json.status_code, 200)
        trunc_payload = res_trunc_json.json()
        self.assertTrue(trunc_payload["truncated"])
        self.assertIn("[DIFF TRUNCATED]", res_trunc_html.text)

        # 4. Authorization enforces Capability.WORKSPACE_DIFF (403 when denied)
        base_policy = bootstrap_authorization_policy(web_principal_id="operator:local")
        denied_policy = StaticAuthorizationPolicy(
            schema_version=base_policy.schema_version,
            roles={
                name: caps - {Capability.WORKSPACE_DIFF}
                for name, caps in base_policy.roles.items()
            },
            grants=base_policy.grants,
            policy_id="no-workspace-diff",
        )
        self.service.authorization = AuthorizationService(denied_policy)
        denied_app = create_app(settings=settings, service=self.service)
        denied_client = TestClient(denied_app)
        res_denied = denied_client.get(f"/workspaces/demo/{workspace.workspace_id}/diff.json")
        self.assertEqual(res_denied.status_code, 403, res_denied.text)

    def test_workspace_diff_json_error_branches_return_400(self):
        submission, detail = self.execute()
        workspace = detail.workspaces[0]
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
        )
        client = TestClient(create_app(settings=settings, service=self.service))

        # ValueError path: unknown workspace id
        missing = client.get("/workspaces/demo/ws_does_not_exist/diff.json")
        self.assertEqual(missing.status_code, 400, missing.text)

        # WorkspaceError path: workspace already cleaned up / removed
        WorkspaceStore(self.project).update(
            submission.task_id,
            workspace.workspace_id,
            cleanup_status="removed",
        )
        removed = client.get(f"/workspaces/demo/{workspace.workspace_id}/diff.json")
        self.assertEqual(removed.status_code, 400, removed.text)
        self.assertIn("workspace_removed", removed.json().get("detail", ""))


if __name__ == "__main__":
    unittest.main()
