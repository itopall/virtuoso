import json
import asyncio
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.authorization import (
    AuthorizationDenied,
    AuthorizationService,
    Capability,
    Principal,
    PrincipalGrant,
    PrincipalSource,
    PrincipalType,
    StaticAuthorizationPolicy,
)
from virtuoso.core.models import (
    CleanupActionType,
    CleanupPlanStatus,
    ExecutionResult,
    PublishStatus,
    RetentionPolicy,
    RetentionRule,
)
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.validation import ValidationPipeline, ValidationProfile
from virtuoso.configuration import Settings
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.gateways.telegram import cleanup_status as telegram_cleanup_status
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.cleanup_store import CleanupStore
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.publish_store import PublishStore
from virtuoso.storage.retention import RETENTION_CATEGORIES
from virtuoso.storage.retention import (
    RetentionConfigurationError,
    load_retention_policy,
)
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.vcs.publish import GitPublishManager
from virtuoso.vcs.worktree import GitWorktreeManager


def git(cwd, *arguments):
    result = subprocess.run(
        ["git", *arguments], cwd=cwd, capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout.strip()


class Writer:
    def __init__(self):
        self.changes = []

    def queue(self, name, content):
        self.changes.append((name, content))

    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        name, content = self.changes.pop(0)
        (Path(execution_path) / name).write_text(content, encoding="utf-8")
        return ExecutionResult(True, "writer", 0, stdout="done")


def retention(**enabled):
    rules = {
        name: RetentionRule(bool(enabled.get(name, False)), 0)
        for name in RETENTION_CATEGORIES
    }
    return RetentionPolicy(1, False, rules, "cleanup-test-policy-v1")


class CleanupBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.project = self.make_project("demo")
        self.initial = git(self.project.project_path, "rev-parse", "HEAD")
        self.worktrees = GitWorktreeManager(
            self.projects, self.projects / ".virtuoso" / "worktrees"
        )
        self.publisher = GitPublishManager(
            self.projects, self.projects / ".virtuoso" / "integration"
        )
        profile = self.root / "validation.json"
        profile.write_text(json.dumps({"profiles": {"default": {"checks": [{
            "name": "pass",
            "command": [sys.executable, "-c", "print('pass')"],
            "timeout_seconds": 5,
            "required": True,
            "working_directory": "task_workspace",
        }]}}}), encoding="utf-8")
        definition = AgentDefinition(
            "writer", "tests.fakes:FakeAdapter", "Writer", True, "fake", 5
        )
        registry = AgentRegistry([definition], default_agent="writer")
        self.writer = Writer()
        registry.register_instance(definition, self.writer)
        self.principal = Principal.local_operator()
        self.service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
            workspace_mode="worktree",
            workspace_manager=self.worktrees,
            validation_pipeline=ValidationPipeline(
                ValidationProfile.from_file(profile), self.worktrees
            ),
            publish_vcs=self.publisher,
            integration_root=self.projects / ".virtuoso" / "integration",
            retention_policy=retention(
                published_task_workspace=True,
                rejected_task_workspace=True,
                published_integration_workspace=True,
            ),
            event_outbox_retry_seconds=0,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def make_project(self, name):
        project = ProjectStore.from_name(self.projects, name)
        (project.project_path / ".gitignore").write_text(".ai/\n", encoding="utf-8")
        (project.project_path / "file.txt").write_text("original\n", encoding="utf-8")
        git(project.project_path, "init", "-b", "trunk")
        git(project.project_path, "config", "user.name", "Virtuoso Test")
        git(project.project_path, "config", "user.email", "test@example.invalid")
        git(project.project_path, "add", ".gitignore", "file.txt")
        git(project.project_path, "commit", "-m", "initial")
        return project

    @staticmethod
    def endpoint(app, path, method="GET"):
        for route in app.routes:
            if route.path == path and method in getattr(route, "methods", set()):
                return route.endpoint
        raise AssertionError(path)

    def execute(self, name="feature.txt", content="feature\n"):
        self.writer.queue(name, content)
        submission = self.service.submit_task("change", project_name="demo")
        self.assertTrue(self.service.execute_task("demo", submission.task_id).success)
        workspace = self.service.get_task("demo", submission.task_id).workspaces[-1]
        return submission, workspace

    def test_cleanup_and_retention_records_use_external_project_state(self):
        store = CleanupStore(self.project)

        self.assertTrue(store.root.is_relative_to(self.project.state_dir))
        self.assertFalse(store.root.is_relative_to(self.project.project_path))
        self.assertEqual(git(self.project.project_path, "status", "--porcelain"), "")

    def accepted(self, name="feature.txt", content="feature\n"):
        submission, workspace = self.execute(name, content)
        snapshot = self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.principal
        )
        review = self.service.review_task(
            "demo", submission.task_id, "accepted", principal=self.principal
        )
        return submission, workspace, snapshot, review

    def published(self):
        submission, workspace, snapshot, review = self.accepted()
        proposal = self.service.create_publish_proposal(
            "demo", submission.task_id, principal=self.principal
        )
        ready = self.service.run_publish_preflight(
            "demo", submission.task_id, proposal.publish_id,
            principal=self.principal,
        )
        published = self.service.publish(
            "demo", submission.task_id, ready.publish_id,
            principal=self.principal,
        )
        self.assertEqual(published.status, PublishStatus.PUBLISHED)
        return submission, workspace, snapshot, review, published

    def test_published_cleanup_is_dry_run_authorized_idempotent_and_preserves_branch(self):
        submission, workspace, snapshot, review, published = self.published()
        workspace_path = self.worktrees.workspace_path(workspace)
        integration_path = self.publisher.integration_path(
            published.integration_workspace
        )
        main_before = git(self.project.project_path, "rev-parse", "HEAD")
        candidates = self.service.discover_cleanup_candidates(
            "demo", principal=self.principal
        )
        eligible = [item for item in candidates if item.eligible]
        self.assertEqual(
            {item.action_type for item in eligible},
            {
                CleanupActionType.REMOVE_TASK_WORKTREE,
                CleanupActionType.REMOVE_INTEGRATION_WORKTREE,
            },
        )

        plan = self.service.create_cleanup_plan(
            "demo", principal=self.principal
        )
        self.assertEqual(plan.status, CleanupPlanStatus.READY)
        self.assertTrue(workspace_path.exists())
        self.assertTrue(integration_path.exists())
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), main_before)

        executed = self.service.execute_cleanup_plan(
            "demo", plan.plan_id, principal=self.principal
        )
        again = self.service.execute_cleanup_plan(
            "demo", plan.plan_id, principal=self.principal
        )
        self.assertEqual(executed.status, CleanupPlanStatus.EXECUTED)
        self.assertEqual(again.to_dict(), executed.to_dict())
        self.assertFalse(workspace_path.exists())
        self.assertFalse(integration_path.exists())
        self.assertEqual(
            git(self.project.project_path, "rev-parse", f"refs/heads/{workspace.branch}"),
            snapshot.commit,
        )
        durable_workspace = WorkspaceStore(self.project).get(
            submission.task_id, workspace.workspace_id
        )
        durable_publish = PublishStore(self.project).get(
            submission.task_id, published.publish_id
        )
        self.assertEqual(durable_workspace.cleanup_status, "removed")
        self.assertEqual(
            durable_publish.integration_workspace.cleanup_status, "removed"
        )
        self.assertEqual(durable_publish.review_id, review.review_id)
        self.assertEqual(durable_publish.snapshot_commit, snapshot.commit)
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), main_before)
        events, _ = OutboxStore(self.project).scan()
        self.assertEqual(
            len([item for item in events if item.event_name == "cleanup.completed"]),
            1,
        )
        audit = read_audit_log(self.project.log_path)
        self.assertEqual(
            len([item for item in audit if item.get("event") == "cleanup.completed"]),
            1,
        )
        (self.project.ai_dir / "outbox" / f"{executed.event_id}.json").unlink()
        self.service.reconcile_events("demo", force=True)
        self.assertEqual(
            OutboxStore(self.project).get(executed.event_id).delivery_status,
            "delivered",
        )
        self.assertEqual(
            len([
                item for item in read_audit_log(self.project.log_path)
                if item.get("event_id") == executed.event_id
            ]),
            1,
        )

    def test_rejected_workspace_changed_after_plan_fails_stale_and_preserves_user_file(self):
        submission, workspace = self.execute("rejected.txt", "review me\n")
        self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.principal
        )
        self.service.review_task(
            "demo", submission.task_id, "rejected",
            principal=self.principal, reason="not accepted",
        )
        candidate = next(
            item for item in self.service.discover_cleanup_candidates(
                "demo", principal=self.principal
            )
            if item.resource_id == workspace.workspace_id
        )
        self.assertTrue(candidate.eligible)
        plan = self.service.create_cleanup_plan(
            "demo", principal=self.principal,
            candidate_ids=[candidate.candidate_id],
        )
        path = self.worktrees.workspace_path(workspace)
        user_file = path / "operator-note.txt"
        user_file.write_text("preserve me\n", encoding="utf-8")

        failed = self.service.execute_cleanup_plan(
            "demo", plan.plan_id, principal=self.principal
        )
        self.assertEqual(failed.status, CleanupPlanStatus.FAILED)
        self.assertEqual(failed.failure_reason, "cleanup_plan_stale")
        self.assertTrue(user_file.exists())
        self.assertEqual(user_file.read_text(), "preserve me\n")

    def test_active_and_path_escape_are_never_eligible(self):
        submission = self.service.submit_task("active", project_name="demo")
        workspace = self.worktrees.create_workspace(
            self.project, submission.task_id, 1
        )
        candidate = next(
            item for item in self.service.discover_cleanup_candidates(
                "demo", principal=self.principal
            )
            if item.resource_id == workspace.workspace_id
        )
        self.assertFalse(candidate.eligible)
        self.assertEqual(candidate.reason, "cleanup_task_active")

        outside = self.root / "outside.txt"
        outside.write_text("safe\n", encoding="utf-8")
        WorkspaceStore(self.project).update(
            submission.task_id, workspace.workspace_id, path=str(self.root)
        )
        escaped = next(
            item for item in self.service.discover_cleanup_candidates(
                "demo", principal=self.principal
            )
            if item.resource_id == workspace.workspace_id
        )
        self.assertFalse(escaped.eligible)
        self.assertIn(escaped.reason, {"cleanup_task_active", "cleanup_workspace_invalid"})
        self.assertEqual(outside.read_text(), "safe\n")

    def test_service_authorization_separates_read_plan_execute_and_denies_agent(self):
        self.published()
        reader = Principal(
            "operator:reader", PrincipalType.OPERATOR, "Reader",
            PrincipalSource.CLI, True,
        )
        planner = Principal(
            "operator:planner", PrincipalType.OPERATOR, "Planner",
            PrincipalSource.CLI, True,
        )
        executor = Principal(
            "operator:executor", PrincipalType.OPERATOR, "Executor",
            PrincipalSource.CLI, True,
        )
        publisher = Principal(
            "operator:publisher", PrincipalType.OPERATOR, "Publisher",
            PrincipalSource.CLI, True,
        )
        agent = Principal(
            "agent:codex", PrincipalType.AGENT, "Codex",
            PrincipalSource.AGENT, True,
        )
        roles = {
            "reader": frozenset({Capability.CLEANUP_READ}),
            "planner": frozenset({Capability.CLEANUP_READ, Capability.CLEANUP_PLAN}),
            "executor": frozenset({Capability.CLEANUP_READ, Capability.CLEANUP_EXECUTE}),
            "publisher": frozenset({Capability.PUBLISH_EXECUTE}),
            "bad-agent": frozenset({Capability.CLEANUP_PLAN, Capability.CLEANUP_EXECUTE}),
        }
        grants = {
            item.principal_id: PrincipalGrant(item, (role,), frozenset({"demo"}))
            for item, role in (
                (reader, "reader"), (planner, "planner"),
                (executor, "executor"), (publisher, "publisher"),
                (agent, "bad-agent"),
            )
        }
        authorization = AuthorizationService(StaticAuthorizationPolicy(
            schema_version=1, roles=roles, grants=grants, policy_id="cleanup-auth-v1"
        ))
        self.service.authorization = authorization
        self.service.cleanup_service.authorization = authorization
        self.assertTrue(self.service.discover_cleanup_candidates("demo", principal=reader))
        with self.assertRaises(AuthorizationDenied):
            self.service.create_cleanup_plan("demo", principal=reader)
        with self.assertRaises(AuthorizationDenied):
            self.service.create_cleanup_plan("demo", principal=publisher)
        with self.assertRaises(AuthorizationDenied):
            self.service.create_cleanup_plan("demo", principal=agent)
        plan = self.service.create_cleanup_plan("demo", principal=planner)
        with self.assertRaises(AuthorizationDenied):
            self.service.execute_cleanup_plan(
                "demo", plan.plan_id, principal=planner
            )
        executed = self.service.execute_cleanup_plan(
            "demo", plan.plan_id, principal=executor
        )
        self.assertEqual(executed.status, CleanupPlanStatus.EXECUTED)
        self.assertEqual(executed.created_by, planner.principal_id)
        self.assertEqual(executed.authorized_by, executor.principal_id)

    def test_crash_after_remove_reconciles_without_second_deletion(self):
        submission, workspace, _, _, _ = self.published()
        candidate = next(
            item for item in self.service.discover_cleanup_candidates(
                "demo", principal=self.principal
            )
            if item.resource_id == workspace.workspace_id
        )
        plan = self.service.create_cleanup_plan(
            "demo", principal=self.principal,
            candidate_ids=[candidate.candidate_id],
        )
        store = CleanupStore(self.project)
        authorized = store.update(replace(
            plan,
            status=CleanupPlanStatus.AUTHORIZED,
            authorized_by=self.principal.principal_id,
            authorized_at="2026-08-13T00:00:00+00:00",
        ))
        removal = self.worktrees.remove_worktree(
            self.project,
            workspace,
            authorized.actions[0].expected["vcs_fingerprint"],
            plan.plan_id,
        )
        self.assertTrue(removal.success)

        reconciled = self.service.cleanup_service.reconcile("demo")[0]
        self.assertEqual(reconciled.status, CleanupPlanStatus.EXECUTED)
        self.assertEqual(
            WorkspaceStore(self.project).get(
                submission.task_id, workspace.workspace_id
            ).cleanup_status,
            "removed",
        )
        again = self.service.execute_cleanup_plan(
            "demo", plan.plan_id, principal=self.principal
        )
        self.assertEqual(again.status, CleanupPlanStatus.EXECUTED)

    def test_conflicted_integration_workspace_is_preserved(self):
        submission, workspace, _, _ = self.accepted("file.txt", "task\n")
        (self.project.project_path / "file.txt").write_text("target\n", encoding="utf-8")
        git(self.project.project_path, "add", "file.txt")
        git(self.project.project_path, "commit", "-m", "target conflict")
        proposal = self.service.create_publish_proposal(
            "demo", submission.task_id, principal=self.principal
        )
        conflicted = self.service.run_publish_preflight(
            "demo", submission.task_id, proposal.publish_id,
            principal=self.principal,
        )
        self.assertEqual(conflicted.status, PublishStatus.CONFLICTED)
        candidate = next(
            item for item in self.service.discover_cleanup_candidates(
                "demo", principal=self.principal
            )
            if item.resource_id == conflicted.publish_id
        )
        self.assertFalse(candidate.eligible)
        self.assertTrue(
            self.publisher.integration_path(conflicted.integration_workspace).exists()
        )

    def test_retention_config_is_strict_and_never_enables_automatic_cleanup(self):
        payload = {
            "schema_version": 1,
            "auto_cleanup": False,
            "categories": {
                name: {"eligible": False, "min_age_seconds": 10}
                for name in RETENTION_CATEGORIES
            },
        }
        path = self.root / "retention-test.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        loaded = load_retention_policy(path)
        self.assertFalse(loaded.auto_cleanup)
        self.assertTrue(all(not rule.eligible for rule in loaded.categories.values()))

        payload["auto_cleanup"] = True
        path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(RetentionConfigurationError):
            load_retention_policy(path)
        payload["auto_cleanup"] = False
        payload["categories"]["unknown"] = {
            "eligible": True, "min_age_seconds": 0
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(RetentionConfigurationError):
            load_retention_policy(path)

    def test_web_exposes_dry_run_and_confirmed_post_only_execution(self):
        self.published()
        plan = self.service.create_cleanup_plan(
            "demo", principal=self.principal
        )
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
        )
        app = create_app(settings=settings, service=self.service)
        dashboard = self.endpoint(app, "/")()
        self.assertIn("Retention / Cleanup", dashboard)
        self.assertIn(plan.plan_id, dashboard)
        self.assertIn("confirm(", dashboard)
        self.assertNotIn("delete_task_branch", dashboard)
        route = next(
            item for item in app.routes
            if item.path == "/cleanup/{project}/plans/{plan_id}/execute"
        )
        self.assertEqual(route.methods, {"POST"})

    def test_telegram_cleanup_status_is_read_only_and_capability_checked(self):
        self.published()
        telegram = Principal(
            "telegram:42", PrincipalType.OPERATOR, "Telegram Maintainer",
            PrincipalSource.TELEGRAM, True,
        )
        authorization = AuthorizationService(StaticAuthorizationPolicy(
            schema_version=1,
            roles={"cleanup-viewer": frozenset({Capability.CLEANUP_READ})},
            grants={telegram.principal_id: PrincipalGrant(
                telegram, ("cleanup-viewer",), frozenset({"demo"})
            )},
            policy_id="telegram-cleanup-v1",
        ))
        self.service.authorization = authorization
        self.service.cleanup_service.authorization = authorization
        replies = []

        class Message:
            async def reply_text(self, text):
                replies.append(text)

        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
            telegram_token="123456:test",
            allowed_user_id=42,
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={
                "settings": settings,
                "coordination": self.service,
                "current_project": "demo",
            }),
            args=[],
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42), message=Message()
        )
        asyncio.run(telegram_cleanup_status(update, context))
        self.assertIn("eligible=", replies[-1])
        self.assertIn("yalnız Web/operator", replies[-1])


if __name__ == "__main__":
    unittest.main()
