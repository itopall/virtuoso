import json
import unittest

import test_controlled_delegation as delegation_tests
import test_planner_dag as dag_tests

from virtuoso.core.authorization import (
    AuthorizationDenied,
    Principal,
    PrincipalSource,
    PrincipalType,
)
from virtuoso.core.models import ExecutionResult
from virtuoso.core.observability import (
    UsageCostRates,
    duration_ms,
    paginate,
    validate_provider_usage,
)
from virtuoso.core.plan_publish import PlanPublishService
from virtuoso.gateways.telegram import build_application
from virtuoso.gateways.web import _task_observability_page
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.configuration import Settings
from virtuoso.storage.operation_journal import FilesystemOperationJournal
from virtuoso.storage.task_store import TaskStore
from virtuoso.vcs.publish import GitPublishManager


class UsageAdapter(dag_tests.DagAdapter):
    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        result = super().execute(
            task_path, project_path, control=control, execution_path=execution_path
        )
        return ExecutionResult(
            result.success,
            result.agent,
            result.exit_code,
            stdout="provider output",
            stderr="",
            error_type=result.error_type,
            started_at="2026-08-14T10:00:00+00:00",
            finished_at="2026-08-14T10:00:02+00:00",
            duration_seconds=2.0,
            provider_reported_usage={"input_tokens": 100, "output_tokens": 25},
            usage_source="fake-structured-contract",
        )


class ObservabilityTests(unittest.TestCase):
    setUp = dag_tests.PlannerDagTests.setUp
    tearDown = dag_tests.PlannerDagTests.tearDown
    endpoint = staticmethod(dag_tests.PlannerDagTests.endpoint)
    proposal = dag_tests.PlannerDagTests.proposal
    approve_activate = dag_tests.PlannerDagTests.approve_activate
    node_tasks = dag_tests.PlannerDagTests.node_tasks
    execute_accept = dag_tests.PlannerDagTests.execute_accept

    def _execute_single(self, description="contains PASSWORD=hunter2"):
        task = self.service.submit_task(
            description,
            principal=self.operator,
            agent="worker",
            project_name="demo",
        )
        outcome = self.service.execute_task("demo", task.task_id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        return task

    def _settings(self):
        return Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
            telegram_token="token",
            allowed_user_id=123,
        )

    def test_task_timeline_decision_trace_blocker_and_pagination(self):
        goal, _, version = self.approve_activate(dag_tests.plan_json(
            [("a", "A", "root"), ("b", "B", "Requires A")], [("a", "b")]
        ))
        tasks = self.node_tasks(goal, version)
        blocked = self.service.get_task_observability(
            "demo", tasks["b"].state.id, principal=self.operator, limit=2
        )
        self.assertEqual(blocked["blocker"]["code"], "dependency_pending")
        self.assertLessEqual(len(blocked["timeline"]["items"]), 2)
        self.assertGreaterEqual(blocked["timeline"]["total"], 2)
        self.assertEqual(
            [item["timestamp"] for item in blocked["timeline"]["items"]],
            sorted(item["timestamp"] for item in blocked["timeline"]["items"]),
        )
        self.assertTrue(self.service.execute_task("demo", tasks["a"].state.id).success)
        view = self.service.get_task_observability(
            "demo", tasks["a"].state.id, principal=self.operator
        )
        routing = view["decision_trace"]["routing"][-1]
        self.assertEqual(routing["why_selected"], routing["reason"])
        self.assertEqual(view["decision_trace"]["selected_agent"], "worker")
        self.assertTrue(any(item["kind"] == "execution" for item in view["timeline"]["items"]))
        self.assertEqual(len({span["span_id"] for span in view["spans"]}), len(view["spans"]))

    def test_goal_timeline_exposes_plan_replan_and_task_records(self):
        goal, _, version = self.approve_activate(dag_tests.plan_json([("a", "A", "root")]))
        request = self.service.request_plan_replan(
            "demo", goal.goal_id, version.version_id, "requirements changed",
            principal=self.operator,
        )
        self.assertIsNotNone(request)
        view = self.service.get_goal_observability(
            "demo", goal.goal_id, principal=self.operator
        )
        titles = [item["title"] for item in view["timeline"]["items"]]
        self.assertIn("Goal created", titles)
        self.assertIn("Approved plan version", titles)
        self.assertIn("Re-plan requested", titles)
        self.assertIn("Plan task materialized", titles)
        self.assertEqual(
            view["plan_change_explanation"]["replan_requests"][0]["reason"],
            "requirements changed",
        )

    def test_reviewer_explanation_matches_durable_routing(self):
        task = self._execute_single("review explanation")
        detail = self.service.get_task("demo", task.task_id)
        self.service.snapshot_workspace(
            "demo", detail.workspaces[-1].workspace_id, principal=self.operator
        )
        self.service.run_advisory_review(
            "demo", task.task_id, principal=self.operator, reviewer_name="auto"
        )
        view = self.service.get_task_observability(
            "demo", task.task_id, principal=self.operator
        )
        explanation = view["decision_trace"]["reviewer_routing"][-1]
        persisted = self.service.get_task("demo", task.task_id).reviewer_routings[-1]
        self.assertEqual(explanation["why_selected"], persisted.reason)
        self.assertEqual(explanation["selected_reviewer"], persisted.selected_reviewer)

    def test_usage_unknown_static_cost_and_no_routing_feedback(self):
        unknown = self._execute_single("ordinary usage")
        view = self.service.get_task_observability(
            "demo", unknown.task_id, principal=self.operator
        )
        self.assertIsNone(view["usage_summary"]["known_input_tokens"])
        self.assertIsNone(view["usage_summary"]["known_estimated_cost"])
        self.assertEqual(view["usage_records"][0]["accuracy"]["tokens"], "unknown")

        definition = self.service.agent_registry.get_definition("worker")
        self.service.agent_registry.register_instance(definition, UsageAdapter("worker", []))
        self.service.observability_service.cost_rates = UsageCostRates("0.01", "0.02", "USD")
        known = self._execute_single("structured provider usage")
        known_view = self.service.get_task_observability(
            "demo", known.task_id, principal=self.operator
        )
        summary = known_view["usage_summary"]
        self.assertEqual(summary["known_input_tokens"], 100)
        self.assertEqual(summary["known_output_tokens"], 25)
        self.assertEqual(summary["known_estimated_cost"], "1.5")
        self.assertIsNotNone(summary["duration_ms"])
        # Accounting is read-only: an additional routing decision is unchanged by usage.
        next_task = self.service.submit_task(
            "routing unaffected", principal=self.operator, agent="auto", project_name="demo"
        )
        self.assertTrue(self.service.execute_task("demo", next_task.task_id).success)
        self.assertEqual(
            self.service.get_task("demo", next_task.task_id).state.selected_agent,
            "worker",
        )

    def test_usage_contract_and_clock_safety(self):
        self.assertIsNone(validate_provider_usage({"input_tokens": 1}))
        self.assertIsNone(validate_provider_usage({"input_tokens": -1, "output_tokens": 2}))
        self.assertEqual(
            validate_provider_usage({"input_tokens": 2, "output_tokens": 3})["total_tokens"],
            5,
        )
        self.assertIsNone(duration_ms("2026-08-14T11:00:00+00:00", "2026-08-14T10:00:00+00:00"))
        with self.assertRaisesRegex(ValueError, "cursor"):
            paginate([1, 2], cursor="bad", limit=1)

    def test_replay_is_exact_bounded_redacted_and_deterministic(self):
        task = self._execute_single("Implement safely; API_KEY=very-secret")
        detail = self.service.get_task("demo", task.task_id)
        self.service.snapshot_workspace(
            "demo", detail.workspaces[-1].workspace_id, principal=self.operator
        )
        first = self.service.export_execution_replay(
            "demo", task.task_id, 1, principal=self.operator
        )
        second = self.service.export_execution_replay(
            "demo", task.task_id, 1, principal=self.operator
        )
        self.assertEqual(first["content_fingerprint"], second["content_fingerprint"])
        encoded = json.dumps(first, sort_keys=True)
        self.assertNotIn("very-secret", encoded)
        self.assertIn("[REDACTED]", encoded)
        self.assertNotIn("provider output", encoded)
        detail = self.service.get_task("demo", task.task_id)
        self.assertEqual(
            first["execution_context"]["content_fingerprint"],
            detail.execution_contexts[-1]["content_fingerprint"],
        )
        self.assertEqual(first["routing"]["routing_id"], detail.routings[-1].routing_id)
        self.assertEqual(first["run_result"]["status"], "succeeded")
        self.assertEqual(
            first["workspace"]["snapshot_commit"],
            detail.workspaces[-1].snapshot_commit,
        )
        self.assertLessEqual(len(first["run_result"]["error_excerpt"]), 500)
        markdown = self.service.export_execution_replay(
            "demo", task.task_id, 1, principal=self.operator, format="markdown"
        )
        self.assertIn("Replay is evidence only; it cannot execute.", markdown)
        self.assertEqual(TaskStore(self.project).get_task(task.task_id).state.attempt, 1)

    def test_replay_legacy_missing_usage_and_agent_export_denied(self):
        task = self._execute_single("legacy compatible")
        attempt_path = self.project.tasks_dir / task.task_id / "attempts" / "attempt_001.json"
        payload = json.loads(attempt_path.read_text(encoding="utf-8"))
        payload.pop("provider_reported_usage", None)
        payload.pop("usage_source", None)
        attempt_path.write_text(json.dumps(payload), encoding="utf-8")
        replay = self.service.export_execution_replay(
            "demo", task.task_id, 1, principal=self.operator
        )
        self.assertIsNone(replay["usage"]["provider_reported_usage"])
        agent = Principal("agent:worker", PrincipalType.AGENT, "Worker", PrincipalSource.AGENT, True)
        with self.assertRaises(AuthorizationDenied):
            self.service.export_execution_replay(
                "demo", task.task_id, 1, principal=agent
            )

    def test_task_logs_and_replay_expose_box_evidence_and_preserve_legacy_none(self):
        from virtuoso.core.models import BoxEvidence
        from virtuoso.storage.audit import read_audit_log
        from virtuoso.storage.validation_store import ValidationStore

        task = self._execute_single("box evidence replay and logs")
        expected = BoxEvidence(
            box_mode="required",
            boxed=True,
            box_runtime="bwrap",
            box_network="slirp",
            run_home_isolated=True,
        ).to_dict()

        attempt_path = self.project.tasks_dir / task.task_id / "attempts" / "attempt_001.json"
        attempt_payload = json.loads(attempt_path.read_text(encoding="utf-8"))
        attempt_payload["box_evidence"] = expected
        attempt_path.write_text(json.dumps(attempt_payload), encoding="utf-8")

        run_files = list((self.project.tasks_dir / task.task_id / "runs").glob("run_*.json"))
        self.assertEqual(len(run_files), 1)
        run_payload = json.loads(run_files[0].read_text(encoding="utf-8"))
        run_payload["box_evidence"] = expected
        run_files[0].write_text(json.dumps(run_payload), encoding="utf-8")

        logs = self.service.get_task_logs("demo", task.task_id, principal=self.operator)
        self.assertEqual(logs["attempts"][0]["box_evidence"], expected)

        replay = self.service.export_execution_replay(
            "demo", task.task_id, 1, principal=self.operator
        )
        self.assertEqual(replay["run_result"]["box_evidence"], expected)

        # Legacy records lacking box_evidence must remain readable and default to None.
        attempt_payload.pop("box_evidence", None)
        attempt_path.write_text(json.dumps(attempt_payload), encoding="utf-8")
        run_payload.pop("box_evidence", None)
        run_files[0].write_text(json.dumps(run_payload), encoding="utf-8")
        for val_path in (self.project.tasks_dir / task.task_id / "validations").glob("validation_*.json"):
            val_payload = json.loads(val_path.read_text(encoding="utf-8"))
            for check_item in val_payload.get("checks", []):
                check_item.pop("box_evidence", None)
            val_path.write_text(json.dumps(val_payload), encoding="utf-8")

        legacy_logs = self.service.get_task_logs("demo", task.task_id, principal=self.operator)
        self.assertIsNone(legacy_logs["attempts"][0]["box_evidence"])
        legacy_replay = self.service.export_execution_replay(
            "demo", task.task_id, 1, principal=self.operator
        )
        self.assertIsNone(legacy_replay["run_result"]["box_evidence"])
        self.assertIsNone(TaskStore(self.project).get_run(task.task_id, run_files[0].stem).state.box_evidence)
        for validation in ValidationStore(self.project).scan(task.task_id)[0]:
            for check in validation.checks:
                self.assertIsNone(check.box_evidence)
        self.assertTrue(len(read_audit_log(self.project.log_path, project="demo")) >= 1)

    BOUND_TOKEN = "Zq7Xw9LmPk2Rt"  # fake; its first 7 characters must never be shown

    def _task_with_attempt_fields(self, **fields):
        task = self._execute_single("redaction bound")
        attempt_path = self.project.tasks_dir / task.task_id / "attempts" / "attempt_001.json"
        payload = json.loads(attempt_path.read_text(encoding="utf-8"))
        payload.update(fields)
        attempt_path.write_text(json.dumps(payload), encoding="utf-8")
        return task

    def test_task_logs_stream_secret_split_at_bound_is_not_leaked(self):
        # Stream bound is max(50_000, tail * 2000) = 50_000 for tail=10 (#72).
        line = "o" * (50_000 - len(" Bearer ") - 7) + " Bearer " + self.BOUND_TOKEN
        task = self._task_with_attempt_fields(stdout=line)
        logs = self.service.get_task_logs("demo", task.task_id, principal=self.operator, tail=10)
        self.assertNotIn(self.BOUND_TOKEN[:7], logs["attempts"][0]["stdout"])
        self.assertNotIn(self.BOUND_TOKEN[:7], logs["content"])

    def test_task_logs_error_message_secret_split_at_bound_is_not_leaked(self):
        # error_message is bounded to 1000 characters (#72).
        message = "e" * (1000 - len(" Bearer ") - 7) + " Bearer " + self.BOUND_TOKEN
        task = self._task_with_attempt_fields(error_message=message)
        logs = self.service.get_task_logs("demo", task.task_id, principal=self.operator)
        self.assertNotIn(self.BOUND_TOKEN[:7], logs["attempts"][0]["error_message"])

    def test_agent_session_error_secret_split_at_bound_is_not_leaked(self):
        # Session errors are bounded to 300 characters (#72).
        message = "e" * (300 - len(" Bearer ") - 7) + " Bearer " + self.BOUND_TOKEN
        task = self._task_with_attempt_fields(error_message=message)
        sessions = self.service.list_agent_sessions(
            "demo", principal=self.operator, task_id=task.task_id
        )["sessions"]
        self.assertTrue(sessions)
        for session in sessions:
            self.assertNotIn(self.BOUND_TOKEN[:7], session["error"])

    def test_web_agent_policy_endpoint_reports_baseline_and_requires_observability(self):
        import dataclasses
        from unittest.mock import patch

        from virtuoso.core.authorization import Capability

        for baseline, profile, status in (("pilot", "pilot", "PASS"), ("desktop", "desktop", "WARN")):
            with self.subTest(baseline=baseline):
                settings = dataclasses.replace(
                    self._settings(), agent_policy_baseline=baseline, deployment_profile=profile
                )
                app = create_app(settings=settings, service=self.service)
                payload = self.endpoint(app, "/operations/agent-policy")()
                self.assertEqual(set(payload), {
                    "agent_policy_baseline", "deployment_profile", "status", "summary",
                })
                self.assertEqual(payload["agent_policy_baseline"], baseline)
                self.assertEqual(payload["deployment_profile"], profile)
                self.assertEqual(payload["status"], status)

        app = create_app(settings=self._settings(), service=self.service)
        with patch.object(
            self.service, "require_capability", side_effect=PermissionError("denied")
        ) as require:
            with self.assertRaises(PermissionError):
                self.endpoint(app, "/operations/agent-policy")()
        self.assertEqual(require.call_args.args[1], Capability.OBSERVABILITY_READ)

    def test_web_operations_trace_replay_escape_and_telegram_command(self):
        task = self._execute_single("<script>trace</script>")
        app = create_app(settings=self._settings(), service=self.service)
        paths = {route.path for route in app.routes}
        self.assertIn("/operations", paths)
        self.assertIn("/tasks/{project}/{task_id}/observability", paths)
        self.assertIn("/tasks/{project}/{task_id}/attempts/{attempt}/replay.json", paths)
        operations = self.endpoint(app, "/operations")()
        self.assertIn("Active tasks", operations)
        page = self.endpoint(app, "/tasks/{project}/{task_id}/observability")(
            "demo", task.task_id, None, 50
        )
        self.assertIn("Decision Trace", page)
        self.assertNotIn("<script>trace</script>", page)
        synthetic = self.service.get_task_observability(
            "demo", task.task_id, principal=self.operator
        )
        synthetic["decision_trace"]["task"]["error"] = "<script>trace</script>"
        escaped = _task_observability_page("demo", task.task_id, synthetic, True)
        self.assertIn("&lt;script&gt;trace&lt;/script&gt;", escaped)
        self.assertNotIn("<script>trace</script>", escaped)
        replay_response = self.endpoint(
            app, "/tasks/{project}/{task_id}/attempts/{attempt}/replay.json"
        )("demo", task.task_id, 1)
        self.assertEqual(replay_response.status_code, 200)
        telegram = build_application(settings=self._settings(), service=self.service)
        commands = {
            command
            for group in telegram.handlers.values()
            for handler in group
            for command in getattr(handler, "commands", ())
        }
        self.assertIn("observe", commands)


class ObservabilityDelegationSmokeTests(unittest.TestCase):
    def setUp(self):
        dag_tests.PlannerDagTests.setUp(self)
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
    tearDown = dag_tests.PlannerDagTests.tearDown
    proposal = dag_tests.PlannerDagTests.proposal
    approve_activate = dag_tests.PlannerDagTests.approve_activate
    node_tasks = dag_tests.PlannerDagTests.node_tasks
    endpoint = staticmethod(dag_tests.PlannerDagTests.endpoint)
    _install = delegation_tests.ControlledDelegationTests._install
    _execute_parent_proposal = delegation_tests.ControlledDelegationTests._execute_parent_proposal
    _approve = delegation_tests.ControlledDelegationTests._approve
    _accept_task = delegation_tests.ControlledDelegationTests._accept_task
    _run_specialist = delegation_tests.ControlledDelegationTests._run_specialist
    _parent = delegation_tests.ControlledDelegationTests._parent

    def test_full_trace_delegation_replay_usage_and_publish_smoke(self):
        parent_adapter = self._install("research")
        goal, _, version = self.approve_activate(
            dag_tests.plan_json([("parent", "Parent", "implementation needing research")])
        )
        parent = self.node_tasks(goal, version)["parent"]
        outcome = self.service.execute_task("demo", parent.state.id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        proposal = self.service.get_delegations(
            "demo", parent.state.id, principal=self.operator
        )["delegations"][0]
        _, link = self.service.decide_delegation(
            "demo", parent.state.id, proposal["delegation_id"], "approved",
            principal=self.operator,
        )
        specialist = self._run_specialist(link)
        artifact = self.service.get_task_artifacts(
            "demo", specialist.state.id, principal=self.operator
        )["artifacts"][0]
        self._accept_task(specialist.state.id)
        self.service.decide_artifact(
            "demo", specialist.state.id, artifact["artifact_id"], "accepted",
            principal=self.operator,
        )
        self.service.continue_parent_with_delegation(
            "demo", parent.state.id, proposal["delegation_id"],
            [artifact["artifact_id"]], principal=self.operator,
        )
        self.assertTrue(self.service.execute_task("demo", parent.state.id).success)
        parent_detail = self.service.get_task("demo", parent.state.id)
        current_workspace = max(
            parent_detail.workspaces,
            key=lambda item: (item.attempt, item.created_at),
        )
        snapshot = self.service.snapshot_workspace(
            "demo", current_workspace.workspace_id,
            principal=self.operator,
        )
        refreshed_parent = self.service.get_task("demo", parent.state.id)
        latest_workspace = max(
            refreshed_parent.workspaces,
            key=lambda item: (item.attempt, item.created_at),
        )
        matching_review = next(
            item for item in refreshed_parent.reviews
            if item.review_id == latest_workspace.review_id
        )
        self.assertEqual(latest_workspace.snapshot_commit, snapshot.commit)
        self.assertEqual(matching_review.snapshot_commit, snapshot.commit)
        self.service.review_task(
            "demo", parent.state.id, "accepted", principal=self.operator
        )
        integration = self.service.create_plan_integration(
            "demo", goal.goal_id, version.version_id, principal=self.operator
        )
        integration = self.service.validate_plan_integration(
            "demo", goal.goal_id, integration.integration_id,
            principal=self.operator,
        )
        publish = self.service.create_plan_publish_proposal(
            "demo", goal.goal_id, integration.integration_id,
            principal=self.operator,
        )
        publish = self.service.preflight_plan_publish(
            "demo", goal.goal_id, publish.publish_id, principal=self.operator
        )
        published = self.service.publish_plan(
            "demo", goal.goal_id, publish.publish_id, principal=self.operator
        )
        self.assertEqual(published.status.value, "published")
        replay = self.service.export_execution_replay(
            "demo", parent.state.id, 2, principal=self.operator
        )
        self.assertEqual(
            replay["artifact_handoffs"][0]["content_fingerprint"],
            artifact["content_fingerprint"],
        )
        self.assertIn("research result", parent_adapter.contexts[-1])
        analytics = self.service.get_observability_analytics(
            "demo", principal=self.operator
        )
        self.assertEqual(analytics["delegations"]["proposed"], 1)
        self.assertEqual(analytics["delegations"]["continued"], 1)
        self.assertIsNone(analytics["agents"][0]["known_input_tokens"])
        goal_view = self.service.get_goal_observability(
            "demo", goal.goal_id, principal=self.operator
        )
        kinds = [item["kind"] for item in goal_view["timeline"]["items"]]
        self.assertIn("integration", kinds)
        self.assertIn("publish", kinds)

    def test_authorized_quarantine_retry_is_forward_only_and_denies_invalid(self):
        self._install("research")
        parent, proposal = self._execute_parent_proposal()
        _, link = self._approve(parent, proposal)
        journal = FilesystemOperationJournal(self.project)
        operation = next(
            item for item in journal.scan()[0]
            if item.subject_id == proposal["delegation_id"]
        )
        commit_path = journal.root / operation.operation_id / "commit.json"
        commit_path.unlink()
        issue = self.service.runtime.record_issue(
            project="demo", path=str(journal.root / operation.operation_id),
            record_type="filesystem_operation_ambiguous", error="record conflict",
        )
        result = self.service.retry_quarantined_operation(
            "demo", issue["issue_id"], operation.operation_id,
            principal=self.operator,
        )
        self.assertEqual(result["result"], "reconciled")
        self.assertFalse(result["source_record_mutated"])
        self.assertEqual(
            FilesystemOperationJournal(self.project).get(operation.operation_id).status,
            "committed",
        )
        self.assertEqual(
            TaskStore(self.project).get_task(link.delegated_task_id).state.id,
            link.delegated_task_id,
        )
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.service.retry_quarantined_operation(
                "demo", "issue_missing", operation.operation_id,
                principal=self.operator,
            )

        parent2, proposal2 = self._execute_parent_proposal()
        _, link2 = self._approve(parent2, proposal2)
        operation2 = next(
            item for item in journal.scan()[0]
            if item.subject_id == proposal2["delegation_id"]
        )
        (journal.root / operation2.operation_id / "commit.json").unlink()
        state_path = self.project.tasks_dir / link2.delegated_task_id / "state.json"
        corrupt = json.loads(state_path.read_text(encoding="utf-8"))
        corrupt["delegation_id"] = "delegation_conflict"
        state_path.write_text(json.dumps(corrupt), encoding="utf-8")
        issue2 = self.service.runtime.record_issue(
            project="demo", path=str(journal.root / operation2.operation_id),
            record_type="filesystem_operation_ambiguous", error="identity conflict",
        )
        before = state_path.read_text(encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "still invalid"):
            self.service.retry_quarantined_operation(
                "demo", issue2["issue_id"], operation2.operation_id,
                principal=self.operator,
            )
        self.assertEqual(state_path.read_text(encoding="utf-8"), before)
        self.assertTrue(any(
            item.get("event") == "observability.quarantine_retry"
            and item.get("payload", {}).get("result") == "still_invalid"
            for item in self.service.runtime.read_events()
        ))


if __name__ == "__main__":
    unittest.main()
