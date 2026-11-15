import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_planner_dag import DagAdapter, PlannerDagTests, git, plan_json
from virtuoso.core.authorization import AuthorizationDenied, Principal, PrincipalSource, PrincipalType
from virtuoso.core.models import ExecutionResult
from virtuoso.core.plan_publish import InvalidPlanPublishTransition
from virtuoso.core.plan_publish import PlanPublishService
from virtuoso.core.cleanup import CleanupService
from virtuoso.core.planning import PlanIntegrationStatus, PlanPublishStatus
from virtuoso.core.validation import ValidationPipeline, ValidationProfile
from virtuoso.configuration import Settings
from virtuoso.gateways.telegram import build_application
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.retention import preserve_all_retention_policy
from virtuoso.vcs.publish import GitPublishManager


class NoChangeDagAdapter(DagAdapter):
    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        if "# Inspect" in Path(task_path).read_text():
            return ExecutionResult(True, self.key, 0, stdout="inspected")
        return super().execute(
            task_path,
            project_path,
            control=control,
            execution_path=execution_path,
        )


class PlanPublishTests(PlannerDagTests):
    def setUp(self):
        super().setUp()
        self.publisher = GitPublishManager(
            self.projects, self.projects / ".virtuoso" / "integration"
        )
        self.service.plan_publish_service = PlanPublishService(
            projects_root=self.projects,
            integration_root=self.projects / ".virtuoso" / "integration",
            vcs=self.publisher,
            validation_pipeline=self.service.validation_pipeline,
            authorization=self.service.authorization,
            dispatcher_factory=self.service._dispatcher,
        )
        self.service.cleanup_service = CleanupService(
            projects_root=self.projects,
            policy=preserve_all_retention_policy(),
            authorization=self.service.authorization,
            workspace_manager=self.service.workspace_manager,
            publish_vcs=self.publisher,
            dispatcher_factory=self.service._dispatcher,
        )
    def completed_dag(self):
        goal, _, version = self.approve_activate(plan_json(
            [("a", "A", "root A"), ("b", "B", "root B"), ("c", "C", "join")],
            [("a", "c"), ("b", "c")],
        ))
        tasks = self.node_tasks(goal, version)
        self.execute_accept(tasks["a"])
        self.execute_accept(tasks["b"])
        self.execute_accept(self.node_tasks(goal, version)["c"])
        return goal, version, self.node_tasks(goal, version)

    def completed_no_change_dag(self, *, downstream=True):
        definition = self.service.agent_registry.get_definition("worker")
        self.service.agent_registry.register_instance(
            definition, NoChangeDagAdapter("worker", [])
        )
        nodes = [("inspect", "Inspect", "read only")]
        edges = []
        if downstream:
            nodes.append(("a", "A", "implementation"))
            edges.append(("inspect", "a"))
        payload = json.loads(plan_json(nodes, edges))
        payload["nodes"][0]["required_capabilities"] = ["architecture.analyze"]
        goal, _, version = self.approve_activate(json.dumps(payload))
        tasks = self.node_tasks(goal, version)
        self.execute_accept(tasks["inspect"])
        if downstream:
            self.execute_accept(self.node_tasks(goal, version)["a"])
        return goal, version, self.node_tasks(goal, version)

    def ready_integration(self):
        goal, version, tasks = self.completed_dag()
        integration = self.service.create_plan_integration(
            "demo", goal.goal_id, version.version_id, principal=self.operator
        )
        ready = self.service.validate_plan_integration(
            "demo", goal.goal_id, integration.integration_id,
            principal=self.operator,
        )
        return goal, version, tasks, ready

    def ready_publish(self):
        goal, version, tasks, integration = self.ready_integration()
        proposal = self.service.create_plan_publish_proposal(
            "demo", goal.goal_id, integration.integration_id,
            principal=self.operator,
        )
        ready = self.service.preflight_plan_publish(
            "demo", goal.goal_id, proposal.publish_id, principal=self.operator
        )
        return goal, version, tasks, integration, ready

    def test_exact_dag_integration_applies_each_node_delta_once(self):
        goal, version, tasks, record = self.ready_integration()
        self.assertEqual(record.status, PlanIntegrationStatus.READY)
        self.assertEqual(len(record.node_snapshots), 3)
        self.assertEqual(len(set(item.snapshot_commit for item in record.node_snapshots)), 3)
        workspace = self.publisher.integration_path(
            self.service.plan_publish_service._workspace(record.integration_workspace)
        )
        self.assertEqual((workspace / "a.py").read_text(), "A=1\n")
        self.assertEqual((workspace / "b.py").read_text(), "B=1\n")
        self.assertEqual((workspace / "c.py").read_text(), "C=1\n")
        self.assertEqual(git(workspace, "rev-list", "--count", f"{record.base_target_head}..HEAD"), "1")
        again = self.service.create_plan_integration(
            "demo", goal.goal_id, version.version_id, principal=self.operator
        )
        self.assertEqual(again.integration_id, record.integration_id)
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.main)

    def test_accepted_no_change_root_snapshot_integrates_and_is_idempotent(self):
        goal, version, tasks = self.completed_no_change_dag()
        inspection = self.service.get_task("demo", tasks["inspect"].state.id)
        inspection_workspace = inspection.workspaces[-1]
        downstream = self.service.get_task("demo", tasks["a"].state.id)
        self.assertEqual(inspection_workspace.snapshot_commit, self.main)
        self.assertEqual(inspection_workspace.base_revision, self.main)
        self.assertEqual(inspection_workspace.changed_files, [])

        integration = self.service.create_plan_integration(
            "demo", goal.goal_id, version.version_id, principal=self.operator
        )
        ready = self.service.validate_plan_integration(
            "demo", goal.goal_id, integration.integration_id,
            principal=self.operator,
        )
        again = self.service.create_plan_integration(
            "demo", goal.goal_id, version.version_id, principal=self.operator
        )

        self.assertEqual(ready.status, PlanIntegrationStatus.READY)
        self.assertEqual(again.integration_id, integration.integration_id)
        self.assertEqual(
            [item.snapshot_commit for item in integration.node_snapshots],
            [self.main, downstream.reviews[-1].snapshot_commit],
        )
        workspace = self.publisher.integration_path(
            self.service.plan_publish_service._workspace(
                integration.integration_workspace
            )
        )
        self.assertEqual((workspace / "a.py").read_text(), "A=1\n")
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.main)

    def test_noop_provenance_rejects_parentless_different_commit_and_tree_mismatch(self):
        tree = git(self.project.project_path, "rev-parse", "HEAD^{tree}")
        different_root = git(
            self.project.project_path,
            "commit-tree", tree, "-m", "different root identity",
        )
        self.assertFalse(
            self.publisher._verify_snapshot_parent(
                self.project.project_path,
                different_root,
                self.main,
                allow_noop=True,
            )
        )

        fake_commit = "a" * 40
        with mock.patch.object(
            self.publisher,
            "_git",
            side_effect=(
                SimpleNamespace(success=True, stdout=""),
                SimpleNamespace(success=True, stdout="b" * 40),
                SimpleNamespace(success=True, stdout="c" * 40),
            ),
        ):
            self.assertFalse(
                self.publisher._verify_snapshot_parent(
                    self.project.project_path,
                    fake_commit,
                    fake_commit,
                    allow_noop=True,
                )
            )

    def test_no_change_snapshot_requires_current_accepted_review(self):
        goal, version, tasks = self.completed_no_change_dag(downstream=False)
        detail = self.service.get_task("demo", tasks["inspect"].state.id)
        review = detail.reviews[-1]
        review_path = (
            self.project.tasks_dir / review.task_id / "reviews"
            / f"{review.review_id}.json"
        )
        payload = json.loads(review_path.read_text())
        payload["status"] = "rejected"
        payload["decision"] = "rejected"
        review_path.write_text(json.dumps(payload))

        with self.assertRaisesRegex(
            InvalidPlanPublishTransition, "plan_node_not_accepted"
        ):
            self.service.create_plan_integration(
                "demo", goal.goal_id, version.version_id, principal=self.operator
            )

    def test_no_change_snapshot_requires_validation_record(self):
        goal, version, tasks = self.completed_no_change_dag(downstream=False)
        detail = self.service.get_task("demo", tasks["inspect"].state.id)
        review = detail.reviews[-1]
        validation_path = (
            self.project.tasks_dir / review.task_id / "validations"
            / f"{review.validation_id}.json"
        )
        validation_path.unlink()

        with self.assertRaisesRegex(
            InvalidPlanPublishTransition, "plan_noop_snapshot_provenance_invalid"
        ):
            self.service.create_plan_integration(
                "demo", goal.goal_id, version.version_id, principal=self.operator
            )

    def test_no_change_snapshot_requires_matching_fingerprint(self):
        goal, version, tasks = self.completed_no_change_dag(downstream=False)
        detail = self.service.get_task("demo", tasks["inspect"].state.id)
        review = detail.reviews[-1]
        validation_path = (
            self.project.tasks_dir / review.task_id / "validations"
            / f"{review.validation_id}.json"
        )
        payload = json.loads(validation_path.read_text())
        payload["workspace_fingerprint"] = "sha256:" + "0" * 64
        validation_path.write_text(json.dumps(payload))

        with self.assertRaisesRegex(
            InvalidPlanPublishTransition, "plan_noop_snapshot_provenance_invalid"
        ):
            self.service.create_plan_integration(
                "demo", goal.goal_id, version.version_id, principal=self.operator
            )

    def test_changed_snapshot_keeps_exact_parent_requirement(self):
        changed = self.project.project_path / "changed.txt"
        changed.write_text("changed\n")
        git(self.project.project_path, "add", "changed.txt")
        git(self.project.project_path, "commit", "-m", "changed snapshot")
        child = git(self.project.project_path, "rev-parse", "HEAD")

        self.assertTrue(
            self.publisher._verify_snapshot_parent(
                self.project.project_path, child, self.main
            )
        )
        self.assertFalse(
            self.publisher._verify_snapshot_parent(
                self.project.project_path, child, child
            )
        )

    def test_plan_validation_failure_blocks_publish(self):
        goal, version, _ = self.completed_dag()
        integration = self.service.create_plan_integration(
            "demo", goal.goal_id, version.version_id, principal=self.operator
        )
        profile = self.root / "plan-fail.json"
        profile.write_text(json.dumps({"profiles": {"default": {"checks": [{
            "name": "fail", "command": [sys.executable, "-c", "raise SystemExit(2)"],
            "timeout_seconds": 5, "required": True,
            "working_directory": "integration_workspace",
        }]}}}))
        failing = ValidationPipeline(
            ValidationProfile.from_file(profile), self.service.workspace_manager
        )
        self.service.plan_publish_service.validation_pipeline = failing
        failed = self.service.validate_plan_integration(
            "demo", goal.goal_id, integration.integration_id,
            principal=self.operator,
        )
        self.assertEqual(failed.status, PlanIntegrationStatus.VALIDATION_FAILED)
        with self.assertRaises(InvalidPlanPublishTransition):
            self.service.create_plan_publish_proposal(
                "demo", goal.goal_id, integration.integration_id,
                principal=self.operator,
            )
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.main)

    def test_plan_integration_text_conflict_preserves_workspace_and_target(self):
        goal, _, version = self.approve_activate(plan_json(
            [("left", "Left", "left"), ("right", "Right", "right")]
        ))
        tasks = self.node_tasks(goal, version)
        self.execute_accept(tasks["left"]); self.execute_accept(tasks["right"])
        conflicted = self.service.create_plan_integration(
            "demo", goal.goal_id, version.version_id, principal=self.operator
        )
        self.assertEqual(conflicted.status, PlanIntegrationStatus.CONFLICTED)
        workspace = self.service.plan_publish_service._workspace(conflicted.integration_workspace)
        self.assertTrue(self.publisher.integration_path(workspace).exists())
        self.assertIn("shared.txt", workspace.conflicts)
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.main)
        with self.assertRaises(InvalidPlanPublishTransition):
            self.service.create_plan_publish_proposal(
                "demo", goal.goal_id, conflicted.integration_id,
                principal=self.operator,
            )

    def test_publish_requires_explicit_operator_and_is_idempotent_traceable(self):
        goal, version, tasks, integration, ready = self.ready_publish()
        self.assertEqual(ready.status, PlanPublishStatus.READY)
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.main)
        published = self.service.publish_plan(
            "demo", goal.goal_id, ready.publish_id, principal=self.operator
        )
        again = self.service.publish_plan(
            "demo", goal.goal_id, ready.publish_id, principal=self.operator
        )
        self.assertEqual(published.status, PlanPublishStatus.PUBLISHED)
        self.assertEqual(again.merge_commit, published.merge_commit)
        parents = git(self.project.project_path, "show", "-s", "--format=%P", published.merge_commit).split()
        self.assertEqual(parents, [self.main, integration.integration_commit])
        self.assertEqual(git(self.project.project_path, "log", "--format=%H", "--merges").splitlines().count(published.merge_commit), 1)
        details = self.service.get_plan_details("demo", goal.goal_id)
        self.assertEqual(details["plan_publishes"][-1]["integration_id"], integration.integration_id)
        self.assertEqual({item["task_id"] for item in integration.to_dict()["node_snapshots"]}, {item.state.id for item in tasks.values()})

    def test_target_stale_after_ready_preflight_never_rebases(self):
        goal, _, _, _, ready = self.ready_publish()
        (self.project.project_path / "external.txt").write_text("advance\n")
        git(self.project.project_path, "add", "external.txt")
        git(self.project.project_path, "commit", "-m", "advance target")
        advanced = git(self.project.project_path, "rev-parse", "HEAD")
        failed = self.service.publish_plan(
            "demo", goal.goal_id, ready.publish_id, principal=self.operator
        )
        self.assertEqual(failed.status, PlanPublishStatus.FAILED)
        self.assertEqual(failed.failure_reason, "plan_publish_target_stale")
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), advanced)

    def test_crash_after_merge_reconciles_without_duplicate(self):
        goal, _, _, _, ready = self.ready_publish()
        store = PlanStore(self.project)
        authorized = store.update_publish(ready.__class__(
            **{**ready.to_dict(), "status": PlanPublishStatus.AUTHORIZED,
               "authorized_by": self.operator.principal_id,
               "authorization_at": ready.created_at}
        ))
        workspace = self.service.plan_publish_service._workspace(authorized.integration_workspace)
        result = self.publisher.merge_snapshot(
            self.project.project_path, workspace, authorized.preflight_fingerprint,
            authorized.publish_id, self.operator.principal_id,
        )
        self.assertTrue(result.success)
        reconciled = self.service.plan_publish_service.reconcile("demo")[0]
        again = self.service.publish_plan(
            "demo", goal.goal_id, ready.publish_id, principal=self.operator
        )
        self.assertEqual(reconciled.status, PlanPublishStatus.PUBLISHED)
        self.assertEqual(again.merge_commit, result.merge_commit)
        self.assertEqual(git(self.project.project_path, "log", "--format=%H", "--merges").splitlines().count(result.merge_commit), 1)

    def test_agent_denied_and_plan_completion_never_auto_publishes(self):
        goal, version, _ = self.completed_dag()
        self.assertEqual(PlanStore(self.project).publishes(goal.goal_id)[0], [])
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.main)
        agent = Principal("agent:planner", PrincipalType.AGENT, "Planner", PrincipalSource.AGENT, True)
        with self.assertRaises(AuthorizationDenied):
            self.service.create_plan_integration(
                "demo", goal.goal_id, version.version_id, principal=agent
            )

    def test_plan_cancellation_stops_future_release_and_preserves_history(self):
        goal, _, version = self.approve_activate(plan_json(
            [("a", "A", "root"), ("b", "B", "depends")], [("a", "b")]
        ))
        tasks = self.node_tasks(goal, version)
        cancelled = self.service.cancel_plan(
            "demo", goal.goal_id, version.version_id, principal=self.operator
        )
        self.assertEqual(cancelled.status.value, "cancelled")
        self.assertTrue(all(self.service.get_task("demo", item.state.id).state.status.value == "blocked" for item in tasks.values()))
        self.service.reconcile_plans("demo")
        self.assertEqual(PlanStore(self.project).get_execution(goal.goal_id, version.version_id).status.value, "cancelled")

    def test_plan_integration_retention_is_preserve_first_and_events_durable(self):
        goal, _, _, integration = self.ready_integration()
        candidates = self.service.discover_cleanup_candidates(
            "demo", principal=self.operator
        )
        candidate = next(item for item in candidates if item.resource_id == integration.integration_id)
        self.assertFalse(candidate.eligible)
        self.assertEqual(candidate.reason, "retention_preserve_policy")
        events, _ = OutboxStore(self.project).scan()
        self.assertIn("plan.integration_completed", [item.event_name for item in events])

    def test_web_controls_and_telegram_plan_publish_status_are_read_only_safe(self):
        goal, _, _, integration, ready = self.ready_publish()
        settings = Settings(
            repository_root=self.root, projects_root=self.projects,
            agent_config=self.root / "agents.json", plugin_root=self.root / "plugins",
            telegram_token="token", allowed_user_id=123,
        )
        app = create_app(settings=settings, service=self.service)
        paths = {route.path for route in app.routes}
        self.assertIn("/goals/{project}/{goal_id}/versions/{version_id}/integrations", paths)
        self.assertIn("/goals/{project}/{goal_id}/plan-publishes/{publish_id}/publish", paths)
        dashboard = self.endpoint(app, "/")()
        self.assertIn("Plan Integration", dashboard)
        self.assertIn("Plan Publish", dashboard)
        self.assertIn("Publish Plan", dashboard)
        self.assertIn("confirm(", dashboard)
        telegram = build_application(settings=settings, service=self.service)
        commands = {command for group in telegram.handlers.values() for handler in group for command in getattr(handler, "commands", ())}
        self.assertIn("planpublishstatus", commands)

    def test_corrupt_plan_record_is_reported_without_repair(self):
        goal, proposal = self.proposal(plan_json([("a", "A", "a")]))
        path = self.project.ai_dir / "goals" / goal.goal_id / "plans" / f"{proposal.plan_id}.json"
        path.write_text("{broken", encoding="utf-8")
        self.service.list_goals("demo", principal=self.operator)
        issues = self.service.list_issues()
        self.assertTrue(any(item["record_type"] == "plan_proposal" for item in issues))
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")


if __name__ == "__main__":
    import unittest
    unittest.main()
