import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_planner_dag as dag_tests
import test_remote_delivery as remote_tests

from virtuoso.core.authorization import (
    AuthorizationDenied, AuthorizationService, Capability, Principal, PrincipalGrant,
    PrincipalSource, PrincipalType, StaticAuthorizationPolicy,
)
from virtuoso.core.project_policy import (
    HARD_SAFETY_INVARIANTS, POLICY_FIELD_CLASSIFICATION, PolicyDenied,
    PolicyFieldClass, PolicyValidationError, ProjectPolicy,
    SystemPolicyBounds, apply_system_bounds, build_policy, effective_policy,
    legacy_effective_policy, policy_fingerprint, profile_rules, WorkflowProfile,
)
from virtuoso.core.remote_delivery_service import RemoteDeliveryError
from virtuoso.gateways.web import _project_policy_diff_page, _project_policy_page
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.storage.artifact_store import ArtifactStore
from virtuoso.storage.operation_journal import FilesystemOperationJournal
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_policy_store import ProjectPolicyStore
from virtuoso.storage.remote_delivery_store import RemoteDeliveryStore
from virtuoso.storage.task_store import TaskStore


plan_json = dag_tests.plan_json


class ProjectPolicyTests(unittest.TestCase):
    setUp = dag_tests.PlannerDagTests.setUp
    tearDown = dag_tests.PlannerDagTests.tearDown
    proposal = dag_tests.PlannerDagTests.proposal
    approve_activate = dag_tests.PlannerDagTests.approve_activate
    node_tasks = dag_tests.PlannerDagTests.node_tasks
    endpoint = staticmethod(dag_tests.PlannerDagTests.endpoint)

    def draft(self, profile="standard", overrides=None):
        return self.service.create_project_policy_draft(
            "demo", profile, overrides or {}, principal=self.operator
        )

    def activate(self, record):
        return self.service.activate_project_policy(
            "demo", record.policy_id, principal=self.operator
        )

    def test_profiles_and_effective_fingerprints_are_deterministic(self):
        for name in ("prototype", "standard", "strict"):
            left = profile_rules(name)
            right = profile_rules(name)
            self.assertEqual(left, right)
            self.assertEqual(
                policy_fingerprint("demo", 1, WorkflowProfile(name), left),
                policy_fingerprint("demo", 1, WorkflowProfile(name), right),
            )
        self.assertFalse(profile_rules("prototype").remote_delivery.remote_delivery_enabled)
        self.assertTrue(profile_rules("strict").review.advisory_review_required)
        self.assertTrue(HARD_SAFETY_INVARIANTS.force_push_forbidden)

    def test_safety_relaxation_negative_smoke_unknown_and_hard_data_fail_closed(self):
        invalid = [
            ("unknown", {}),
            ("standard", {"unknown": {"x": True}}),
            ("standard", {"execution": {"mystery": True}}),
            ("prototype", {"remote_delivery": {"no_force": False}}),
            ("prototype", {"review": {"human_review_required": False}}),
            ("prototype", {"delegation": {"max_depth": 2}}),
        ]
        for profile, overrides in invalid:
            with self.subTest(profile=profile, overrides=overrides):
                with self.assertRaises(PolicyValidationError):
                    self.draft(profile, overrides)
        self.assertTrue(self.service.policy_service.resolve("demo").legacy)
        self.assertEqual(ProjectPolicyStore(self.project).policies()[0], [])

    def test_persisted_wrong_types_and_non_overridable_fields_fail_closed(self):
        draft = self.draft()
        raw = draft.to_dict()
        raw["rules"]["review"]["advisory_review_enabled"] = 1
        with self.assertRaisesRegex(PolicyValidationError, "type_invalid"):
            ProjectPolicy.from_dict(raw)
        with self.assertRaisesRegex(PolicyValidationError, "system_policy_override_forbidden"):
            self.draft("standard", {"execution": {"execution_timeout_ceiling": 10}})
        self.assertEqual(
            POLICY_FIELD_CLASSIFICATION["remote_delivery.no_force"],
            PolicyFieldClass.HARD,
        )
        self.assertEqual(
            POLICY_FIELD_CLASSIFICATION["execution.execution_timeout_ceiling"],
            PolicyFieldClass.SYSTEM,
        )
        self.assertEqual(
            POLICY_FIELD_CLASSIFICATION["execution.allowed_agent_keys"],
            PolicyFieldClass.PROJECT_OVERRIDABLE,
        )

    def test_empty_remote_intersection_denies_instead_of_becoming_unrestricted(self):
        policy = legacy_effective_policy("demo")
        remote = replace(
            policy.rules.remote_delivery,
            remote_delivery_enabled=True,
            github_pr_enabled=True,
            allowed_remotes=("upstream",),
        )
        policy = replace(policy, rules=replace(policy.rules, remote_delivery=remote))
        bounded = apply_system_bounds(
            policy,
            SystemPolicyBounds(
                remote_delivery_enabled=True,
                github_pr_enabled=True,
                allowed_remotes=("origin",),
            ),
        )
        self.assertFalse(bounded.rules.remote_delivery.remote_delivery_enabled)
        self.assertFalse(bounded.rules.remote_delivery.github_pr_enabled)
        self.assertEqual(bounded.rules.remote_delivery.allowed_remotes, ())
        self.assertEqual(
            bounded.sources["remote_delivery.remote_delivery_enabled"],
            "system_upper_bound",
        )

    def test_standard_project_smoke_draft_activation_history_and_immutable_definition(self):
        legacy = self.service.policy_service.resolve("demo")
        draft = self.draft("standard", {"delegation": {"delegation_enabled": False}})
        self.assertEqual(self.service.policy_service.resolve("demo").fingerprint, legacy.fingerprint)
        diff = self.service.compare_project_policy("demo", draft.policy_id, principal=self.operator)
        self.assertTrue(any(item.rule == "delegation.delegation_enabled" for item in diff))
        active = self.activate(draft)
        self.assertFalse(active.rules.delegation.delegation_enabled)
        stored = ProjectPolicyStore(self.project).get_policy(draft.policy_id)
        self.assertEqual(stored.status.value, "draft")
        history, issues = self.service.policy_service.history("demo")
        self.assertFalse(issues)
        self.assertEqual(history[-1].status.value, "effective")
        self.assertEqual(history[-1].effective_from, active.effective_from)
        operations, issues = FilesystemOperationJournal(self.project).scan()
        self.assertFalse(issues)
        self.assertEqual(operations[-1].operation_type, "policy_activation")
        self.assertEqual(operations[-1].status, "committed")

    def test_activation_crash_reconciles_exact_forward_records(self):
        first = self.draft("standard")
        self.activate(first)
        second = self.draft("strict")
        original = ProjectPolicyStore.set_current
        with patch.object(ProjectPolicyStore, "set_current", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                self.activate(second)
        self.assertEqual(self.service.policy_service.resolve("demo").policy_id, first.policy_id)
        with patch.object(ProjectPolicyStore, "set_current", original):
            repaired, issues = self.service.policy_service.reconcile("demo")
        self.assertFalse(issues)
        self.assertIn(second.policy_id, repaired)
        self.assertEqual(self.service.policy_service.resolve("demo").policy_id, second.policy_id)
        self.assertEqual(len(ProjectPolicyStore(self.project).activations()[0]), 2)

    def test_policy_and_authorization_and_system_upper_bounds_both_apply(self):
        draft = self.draft("standard", {"remote_delivery": {"remote_delivery_enabled": True, "github_pr_enabled": True}})
        active = self.activate(draft)
        self.assertFalse(active.rules.remote_delivery.remote_delivery_enabled)
        explanation = self.service.policy_service.explain("demo", "remote_delivery.remote_delivery_enabled")
        self.assertFalse(explanation.allowed)
        self.assertEqual(explanation.source, "system_upper_bound")
        with self.assertRaises(PolicyDenied):
            self.service.policy_service.require("demo", "remote_delivery.remote_delivery_enabled")
        viewer = Principal("operator:viewer", PrincipalType.OPERATOR, "Viewer", PrincipalSource.WEB, True)
        auth = AuthorizationService(StaticAuthorizationPolicy(
            schema_version=1,
            roles={"reader": frozenset({Capability.POLICY_READ})},
            grants={viewer.principal_id: PrincipalGrant(viewer, ("reader",), frozenset({"demo"}))},
            policy_id="reader-only",
        ))
        with self.assertRaises(AuthorizationDenied):
            auth.require(viewer, Capability.POLICY_ACTIVATE, "demo")

    def test_agent_cannot_propose_or_activate_even_with_direct_calls(self):
        agent = Principal(
            "agent:planner", PrincipalType.AGENT, "Planner",
            PrincipalSource.AGENT, True,
        )
        with self.assertRaises(AuthorizationDenied):
            self.service.create_project_policy_draft(
                "demo", "standard", {}, principal=agent
            )
        draft = self.draft("standard")
        with self.assertRaises(AuthorizationDenied):
            self.service.activate_project_policy(
                "demo", draft.policy_id, principal=agent
            )

    def test_agent_allowlist_only_narrows_and_never_grants_capability(self):
        draft = self.draft("standard", {"execution": {"allowed_agent_keys": ["reviewer"]}})
        self.activate(draft)
        goal, _, version = self.approve_activate(plan_json([("a", "A", "implementation")]))
        task = self.node_tasks(goal, version)["a"]
        result = self.service.execute_task("demo", task.state.id)
        self.assertFalse(result.success)
        self.assertEqual(result.result.error_type, "no_eligible_agent")
        self.assertIsNone(self.service.get_task("demo", task.state.id).state.selected_agent)

    def test_attempt_policy_freeze_plan_binding_and_policy_change_smoke(self):
        v1 = self.draft("standard")
        effective_v1 = self.activate(v1)
        goal, _, version = self.approve_activate(plan_json([
            ("a", "A", "first"), ("b", "B", "second"),
        ]))
        self.assertEqual(version.policy_fingerprint, effective_v1.fingerprint)
        tasks = self.node_tasks(goal, version)
        context_a = self.service.artifact_service.create_execution_context(
            self.project, tasks["a"].state.id, 1, "run_a", "worker"
        )
        v2 = self.draft("strict")
        effective_v2 = self.activate(v2)
        context_b = self.service.artifact_service.create_execution_context(
            self.project, tasks["b"].state.id, 1, "run_b", "worker"
        )
        self.assertEqual(context_a.policy_fingerprint, effective_v1.fingerprint)
        self.assertEqual(context_b.policy_fingerprint, effective_v2.fingerprint)
        self.assertNotEqual(context_a.policy_fingerprint, context_b.policy_fingerprint)
        persisted = ArtifactStore(self.project).get_context(tasks["a"].state.id, context_a.context_id)
        self.assertEqual(persisted.policy_id, v1.policy_id)
        self.assertEqual(PlanStore(self.project).get_version(goal.goal_id, version.version_id).policy_fingerprint, effective_v1.fingerprint)

    def test_execution_replay_exposes_frozen_policy_at_top_level(self):
        effective = self.activate(self.draft("standard"))
        goal, _, version = self.approve_activate(plan_json([("a", "A", "work")]))
        task = self.node_tasks(goal, version)["a"]
        outcome = self.service.execute_task("demo", task.state.id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        replay = self.service.export_execution_replay(
            "demo", task.state.id, 1, principal=self.operator
        )
        self.assertEqual(replay["policy_id"], effective.policy_id)
        self.assertEqual(replay["policy_version"], effective.version)
        self.assertEqual(replay["policy_fingerprint"], effective.fingerprint)

    def test_non_parallel_plan_policy_releases_one_root_at_a_time(self):
        self.activate(self.draft("standard", {"planning": {"allow_parallel_nodes": False}}))
        goal, _, version = self.approve_activate(plan_json([
            ("a", "A", "first root"), ("b", "B", "second root"),
        ]))
        states = [item.state.status.value for item in self.node_tasks(goal, version).values()]
        self.assertEqual(states.count("queued"), 1)
        self.assertEqual(states.count("blocked"), 1)

    def test_strict_review_requires_advisory_and_disables_second_opinion(self):
        self.activate(self.draft("strict"))
        goal, _, version = self.approve_activate(plan_json([("a", "A", "work")]))
        task = self.node_tasks(goal, version)["a"]
        outcome = self.service.execute_task("demo", task.state.id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        workspace = max(self.service.get_task("demo", task.state.id).workspaces, key=lambda item: item.attempt)
        self.service.snapshot_workspace("demo", workspace.workspace_id, principal=self.operator)
        with self.assertRaisesRegex(Exception, "advisory_review_required"):
            self.service.review_task("demo", task.state.id, "accepted", principal=self.operator)
        suggestion = self.service.run_advisory_review(
            "demo", task.state.id, principal=self.operator
        )
        with self.assertRaisesRegex(Exception, "second_opinion_disabled"):
            self.service.run_advisory_review("demo", task.state.id, principal=self.operator)
        accepted = self.service.review_task(
            "demo", task.state.id, "accepted", principal=self.operator,
            advisory_suggestion_id=suggestion.suggestion_id,
        )
        self.assertEqual(accepted.status.value, "accepted")

    def test_activation_ambiguity_is_quarantined_and_exact_retry_recovers(self):
        first = self.draft("standard")
        self.activate(first)
        second = self.draft("strict")
        original = ProjectPolicyStore.set_current
        with patch.object(ProjectPolicyStore, "set_current", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                self.activate(second)
        store = ProjectPolicyStore(self.project)
        policy_path = store.versions_dir / f"{second.policy_id}.json"
        original_text = policy_path.read_text(encoding="utf-8")
        corrupted = json.loads(original_text)
        corrupted["fingerprint"] = "sha256:" + "0" * 64
        policy_path.write_text(json.dumps(corrupted), encoding="utf-8")
        repaired, issues = self.service.policy_service.reconcile("demo")
        self.assertFalse(repaired)
        self.assertTrue(issues)
        issue = next(
            item for item in self.service.runtime.read_issues()
            if item["record_type"] == "policy_activation_ambiguous"
        )
        operation = next(
            item for item in FilesystemOperationJournal(self.project).scan()[0]
            if item.operation_type == "policy_activation" and item.status == "started"
        )
        policy_path.write_text(original_text, encoding="utf-8")
        with patch.object(ProjectPolicyStore, "set_current", original):
            result = self.service.retry_quarantined_operation(
                "demo", issue["issue_id"], operation.operation_id,
                principal=self.operator,
            )
        self.assertEqual(result["result"], "reconciled")
        self.assertEqual(self.service.policy_service.resolve("demo").policy_id, second.policy_id)

    def test_policy_blockers_artifact_replan_publish_and_replay_are_explicit(self):
        draft = self.draft("standard", {
            "artifact": {"artifacts_enabled": False},
            "replan": {"replanning_enabled": False},
            "publish": {"task_publish_enabled": False, "plan_publish_enabled": False},
            "observability": {"replay_export_enabled": False},
        })
        self.activate(draft)
        for rule in ("artifact.artifacts_enabled", "replan.replanning_enabled", "publish.task_publish_enabled", "observability.replay_export_enabled"):
            decision = self.service.policy_service.explain("demo", rule)
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.reason, "project_policy_denied")

    def test_plan_replay_is_bounded_local_and_policy_aware(self):
        policy = self.activate(self.draft("standard"))
        goal, _, version = self.approve_activate(plan_json([("a", "A", "work")]))
        bundle = self.service.export_plan_replay("demo", goal.goal_id, version.version_id, principal=self.operator)
        self.assertEqual(bundle["policy"]["policy_fingerprint"], policy.fingerprint)
        self.assertEqual(bundle["plan_version"]["version_id"], version.version_id)
        self.assertEqual(bundle["remote_delivery_ids"], [])
        self.assertTrue(bundle["content_fingerprint"].startswith("sha256:"))

    def test_policy_web_history_profile_sources_escape_and_authorization(self):
        draft = self.draft("standard", {"execution": {"denied_agent_keys": ["evil<script>"]}})
        self.activate(draft)
        details = self.service.get_project_policy("demo", principal=self.operator)
        page = _project_policy_page("demo", details, frozenset({Capability.POLICY_PROPOSE.value, Capability.POLICY_ACTIVATE.value}))
        self.assertIn("Workflow profile", page)
        self.assertIn("Policy history", page)
        self.assertIn("project_override", page)
        self.assertNotIn("evil<script>", page)
        diff_page = _project_policy_diff_page(
            "demo", draft.policy_id,
            self.service.compare_project_policy("demo", draft.policy_id, principal=self.operator),
        )
        self.assertIn("<th>Old</th>", diff_page)
        self.assertNotIn("evil<script>", diff_page)
        app = create_app(service=self.service)
        endpoint = self.endpoint(app, "/projects/{project}/policy/{policy_id}/activate", "POST")
        with self.assertRaises(Exception):
            endpoint("demo", draft.policy_id, "wrong")


class RemotePolicyFollowUpTests(unittest.TestCase):
    setUp = remote_tests.RemoteDeliveryTests.setUp
    tearDown = remote_tests.RemoteDeliveryTests.tearDown
    dispatcher = remote_tests.RemoteDeliveryTests.dispatcher
    make_service = remote_tests.RemoteDeliveryTests.make_service
    task_publish = remote_tests.RemoteDeliveryTests.task_publish
    proposal = remote_tests.RemoteDeliveryTests.proposal
    pushed = remote_tests.RemoteDeliveryTests.pushed

    def test_delivery_and_pr_cancellation_are_local_immutable_records(self):
        proposal = self.proposal()
        cancellation = self.service.cancel_delivery("demo", proposal.delivery_id, self.operator, "No longer required")
        self.assertEqual(RemoteDeliveryStore(self.project).get_delivery(proposal.delivery_id).status.value, "cancelled")
        self.assertEqual(self.git.push_calls, [])
        self.assertEqual(cancellation.subject_type, "remote_delivery")
        with self.assertRaises(RemoteDeliveryError):
            self.service.preflight_delivery("demo", proposal.delivery_id, self.operator)

        second = self.service.create_delivery("demo", "task_publish", self.publish.publish_id, self.operator, remote_branch="virtuoso/task/second")
        ready = self.service.preflight_delivery("demo", second.delivery_id, self.operator)
        pushed = self.service.push("demo", ready.delivery_id, self.operator)
        pr = self.service.propose_pull_request("demo", pushed.delivery_id, self.operator)
        pr_cancel = self.service.cancel_pull_request("demo", pr.pr_record_id, self.operator, "Use another target")
        self.assertEqual(pr_cancel.subject_type, "pull_request")
        self.assertEqual(self.pr.create_calls, 0)
        records = self.service.records("demo", self.operator)
        self.assertEqual(len(records["cancellations"]), 2)

    def test_pushed_or_created_remote_objects_cannot_be_locally_rolled_back(self):
        pushed = self.pushed()
        with self.assertRaisesRegex(RemoteDeliveryError, "not_locally_cancellable"):
            self.service.cancel_delivery("demo", pushed.delivery_id, self.operator, "rollback")
        pr = self.service.propose_pull_request("demo", pushed.delivery_id, self.operator)
        ready = self.service.preflight_pull_request("demo", pr.pr_record_id, self.operator)
        created = self.service.create_pull_request("demo", ready.pr_record_id, self.operator)
        with self.assertRaisesRegex(RemoteDeliveryError, "not_locally_cancellable"):
            self.service.cancel_pull_request("demo", created.pr_record_id, self.operator, "close")

    def test_remote_uncertainty_correlates_issue_record_and_normalized_evidence(self):
        proposal = self.proposal()
        self.service.runtime.record_issue(
            project="demo", path=f"remote:{proposal.delivery_id}",
            record_type="remote_delivery_uncertain",
            error="remote_delivery_uncertain",
        )
        view = self.service.uncertainty_view("demo", self.operator)
        self.assertEqual(len(view), 1)
        self.assertEqual(view[0]["record"]["delivery_id"], proposal.delivery_id)
        self.assertEqual(
            view[0]["last_normalized_provider_response"]["status"], "proposed"
        )
        self.assertNotIn("token", json.dumps(view[0]).lower())


if __name__ == "__main__":
    unittest.main()
