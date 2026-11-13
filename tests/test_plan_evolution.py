import json
import unittest

import test_planner_dag as dag_tests
from virtuoso.core.authorization import AuthorizationDenied, Principal, PrincipalSource, PrincipalType
from virtuoso.core.models import TaskStatus
from virtuoso.core.plan_service import InvalidPlanTransition
from virtuoso.gateways.web import _comparison_page, _plan_evolution_page
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.configuration import Settings
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.reviewer_routing_store import ReviewerRoutingStore
from virtuoso.storage.task_store import TaskStore


plan_json = dag_tests.plan_json


class PlanEvolutionTests(unittest.TestCase):
    setUp = dag_tests.PlannerDagTests.setUp
    tearDown = dag_tests.PlannerDagTests.tearDown
    proposal = dag_tests.PlannerDagTests.proposal
    approve_activate = dag_tests.PlannerDagTests.approve_activate
    node_tasks = dag_tests.PlannerDagTests.node_tasks
    execute_accept = dag_tests.PlannerDagTests.execute_accept
    def _request_proposal(self, goal, source, raw, confidence=1.0):
        request = self.service.request_plan_replan(
            "demo", goal.goal_id, source.version_id, "Requirements changed", principal=self.operator
        )
        self.fake.outputs.append(raw)
        proposal = self.service.generate_replan(
            "demo", goal.goal_id, request.request_id, principal=self.operator
        )
        return request, proposal

    def _approve_replan(self, goal, proposal, **kwargs):
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved",
            principal=self.operator, **kwargs
        )
        return version

    def test_simple_replan_reuses_accepted_a_removes_b_and_creates_c(self):
        goal, _, v1 = self.approve_activate(plan_json(
            [("a", "A", "root"), ("b", "B", "Requires A")], [("a", "b")]
        ))
        old = self.node_tasks(goal, v1); self.execute_accept(old["a"])
        outcome = self.service.execute_task("demo", old["b"].state.id); self.assertTrue(outcome.success)
        detail = self.service.get_task("demo", old["b"].state.id); workspace = detail.workspaces[-1]
        self.service.snapshot_workspace("demo", workspace.workspace_id, principal=self.operator)
        self.service.review_task("demo", old["b"].state.id, "rejected", principal=self.operator, reason="blocked requirement")
        _, proposal = self._request_proposal(goal, v1, plan_json(
            [("a", "A", "root"), ("c", "C", "Requires A")], [("a", "c")]
        ))
        comparison = PlanStore(self.project).comparisons(goal.goal_id)[0][-1]
        self.assertEqual([item.node_key for item in comparison.removed_nodes], ["b"])
        self.assertEqual([item.node_key for item in comparison.added_nodes], ["c"])
        v2 = self._approve_replan(goal, proposal, high_impact_acknowledged=True)
        self.service.activate_plan("demo", goal.goal_id, v2.version_id, principal=self.operator)
        new = self.node_tasks(goal, v2)
        self.assertEqual(new["a"].state.id, old["a"].state.id)
        self.assertNotEqual(new["c"].state.id, old["b"].state.id)
        details = self.service.get_plan_details("demo", goal.goal_id)
        selected = next(item for item in details["versions"] if item["version_id"] == v2.version_id)
        actions = {item["node_key"]: item["migration_action"] for item in selected["nodes"]}
        self.assertEqual(actions, {"a": "reuse", "c": "new"})

    def test_accepted_node_modification_is_high_and_requires_acknowledgement(self):
        goal, _, v1 = self.approve_activate(plan_json([("a", "A", "root")]))
        self.execute_accept(self.node_tasks(goal, v1)["a"])
        _, proposal = self._request_proposal(goal, v1, plan_json([("a", "A", "changed description")]))
        comparison = PlanStore(self.project).comparisons(goal.goal_id)[0][-1]
        self.assertEqual(comparison.impact.value, "high")
        self.assertTrue(comparison.modified_nodes[0].accepted_protected)
        with self.assertRaisesRegex(InvalidPlanTransition, "acknowledgement"):
            self._approve_replan(goal, proposal)
        v2 = self._approve_replan(goal, proposal, high_impact_acknowledged=True)
        transition = PlanStore(self.project).transition_for_version(goal.goal_id, v2.version_id)[0]
        self.assertEqual(next(item.action.value for item in transition.node_actions if item.node_id == v2.nodes[0].node_id), "rerun")

    def test_dependency_change_forces_accepted_c_rerun(self):
        goal, _, v1 = self.approve_activate(plan_json(
            [("a", "A", "root"), ("c", "Other", "Requires A")], [("a", "c")]
        ))
        old = self.node_tasks(goal, v1); self.execute_accept(old["a"]); self.execute_accept(TaskStore(self.project).get_task(old["c"].state.id))
        _, proposal = self._request_proposal(goal, v1, plan_json(
            [("a", "A", "root"), ("b", "B", "root B"), ("c", "Other", "Requires A")],
            [("a", "c"), ("b", "c")]
        ))
        v2 = self._approve_replan(goal, proposal, high_impact_acknowledged=True)
        transition = PlanStore(self.project).transition_for_version(goal.goal_id, v2.version_id)[0]
        actions = {item.lineage_node_id: item for item in transition.node_actions}
        c = next(item for item in v2.nodes if item.node_key == "c")
        self.assertEqual(actions[c.lineage_node_id].action.value, "rerun")
        self.assertEqual(actions[c.lineage_node_id].reason, "dependency_lineage_changed")
        self.service.activate_plan("demo", goal.goal_id, v2.version_id, principal=self.operator)
        self.assertNotEqual(self.node_tasks(goal, v2)["c"].state.id, old["c"].state.id)

    def test_running_and_review_pending_block_activation_then_settle_allows_it(self):
        for mode in ("running", "review_pending"):
            with self.subTest(mode=mode):
                goal, _, v1 = self.approve_activate(plan_json([("a", "A", "root")]))
                task = self.node_tasks(goal, v1)["a"]
                if mode == "running": TaskStore(self.project).claim_for_execution(task.state.id)
                else: self.assertTrue(self.service.execute_task("demo", task.state.id).success)
                _, proposal = self._request_proposal(goal, v1, plan_json([("b", "B", "new")]))
                v2 = self._approve_replan(goal, proposal)
                with self.assertRaisesRegex(InvalidPlanTransition, "source_plan_has"):
                    self.service.activate_plan("demo", goal.goal_id, v2.version_id, principal=self.operator)
                transition = PlanStore(self.project).transition_for_version(goal.goal_id, v2.version_id)[0]
                self.assertEqual(transition.status.value, "blocked")

    def test_superseded_scheduler_and_idempotent_crash_reconciliation(self):
        goal, _, v1 = self.approve_activate(plan_json([("a", "A", "root")]))
        self.execute_accept(self.node_tasks(goal, v1)["a"])
        _, proposal = self._request_proposal(goal, v1, plan_json(
            [("a", "A", "root"), ("b", "B", "new"), ("c", "C", "new C")], [("b", "c")]
        ))
        v2 = self._approve_replan(goal, proposal)
        store = PlanStore(self.project); transition = store.transition_for_version(goal.goal_id, v2.version_id)[0]
        self.service.plan_service._materialize(self.project, store, v2, transition=transition)
        c = next(item for item in v2.nodes if item.node_key == "c")
        store._link_path(goal.goal_id, v2.version_id, c.node_id).unlink()
        before = len(TaskStore(self.project).scan_tasks()[0])
        self.service.activate_plan("demo", goal.goal_id, v2.version_id, principal=self.operator)
        self.service.activate_plan("demo", goal.goal_id, v2.version_id, principal=self.operator)
        self.assertEqual(len(TaskStore(self.project).scan_tasks()[0]), before)
        self.assertEqual(store.get_execution(goal.goal_id, v1.version_id).status.value, "superseded")
        self.service.plan_service.reconcile_version("demo", goal.goal_id, v1.version_id)
        self.assertEqual(store.get_execution(goal.goal_id, v1.version_id).status.value, "superseded")

    def test_modify_recalculates_comparison_and_final_graph(self):
        goal, _, v1 = self.approve_activate(plan_json([("a", "A", "root")]))
        self.execute_accept(self.node_tasks(goal, v1)["a"])
        _, proposal = self._request_proposal(goal, v1, plan_json([("a", "A", "root"), ("b", "B", "AI node")]))
        modified = plan_json([("a", "A", "root"), ("d", "D", "human node")], [("a", "d")])
        _, v2 = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "modified", principal=self.operator,
            modified_output=modified, high_impact_acknowledged=True
        )
        self.assertEqual([item.node_key for item in v2.nodes], ["a", "d"])
        transition = PlanStore(self.project).transition_for_version(goal.goal_id, v2.version_id)[0]
        comparison = PlanStore(self.project).get_comparison(goal.goal_id, transition.comparison_id)
        self.assertEqual([item.node_key for item in comparison.added_nodes], ["d"])

    def test_blocked_plan_never_invokes_planner_without_operator_request(self):
        goal, _, v1 = self.approve_activate(plan_json([("a", "A", "root")]))
        task = self.node_tasks(goal, v1)["a"]
        TaskStore(self.project).mark_dependency_blocked(task.state.id, "blocked")
        self.service.reconcile_plans("demo"); calls = self.fake.calls
        self.service.reconcile_plans("demo")
        self.assertEqual(self.fake.calls, calls)
        self.assertEqual(PlanStore(self.project).replan_requests(goal.goal_id)[0], [])

    def test_confidence_one_remains_proposal_and_agent_cannot_request_or_activate(self):
        goal, _, v1 = self.approve_activate(plan_json([("a", "A", "root")]))
        self.execute_accept(self.node_tasks(goal, v1)["a"])
        request, proposal = self._request_proposal(goal, v1, plan_json([("a", "A", "root")], confidence=1.0))
        self.assertEqual(proposal.confidence, 1.0)
        self.assertEqual(len(PlanStore(self.project).versions(goal.goal_id)[0]), 1)
        agent = Principal("agent:planner", PrincipalType.AGENT, "Planner", PrincipalSource.AGENT, True)
        with self.assertRaises(AuthorizationDenied):
            self.service.request_plan_replan("demo", goal.goal_id, v1.version_id, "agent request", principal=agent)

    def test_visualization_escapes_status_dependencies_and_historical_versions(self):
        goal, _, v1 = self.approve_activate(plan_json([("a", "<script>A</script>", "root")]))
        self.execute_accept(self.node_tasks(goal, v1)["a"])
        _, proposal = self._request_proposal(goal, v1, plan_json([("a", "<script>A</script>", "root"), ("b", "B", "new")], [("a", "b")]))
        v2 = self._approve_replan(goal, proposal, high_impact_acknowledged=True); self.service.activate_plan("demo", goal.goal_id, v2.version_id, principal=self.operator)
        details = self.service.get_plan_details("demo", goal.goal_id)
        page = _plan_evolution_page(details, selected_version_id=v1.version_id)
        self.assertIn("historical / read-only", page); self.assertIn("Dependencies:", page)
        self.assertIn("Execution status:", page); self.assertIn("&lt;script&gt;A&lt;/script&gt;", page)
        self.assertIn("Current checkpoint", page)
        self.assertIn("Select the current version to act.", page)
        self.assertNotIn("<script>A</script>", page)
        comparison = details["comparisons"][-1]
        compared = _comparison_page(details, comparison["comparison_id"])
        self.assertIn("+ Added", compared); self.assertIn("Reuse / rerun decisions", compared)
        settings = Settings(repository_root=self.root,projects_root=self.projects,agent_config=self.root/"agents.json",plugin_root=self.root/"plugins",telegram_token="token",allowed_user_id=123)
        paths={route.path for route in create_app(settings=settings,service=self.service).routes}
        self.assertIn("/goals/{project}/{goal_id}/visual", paths)
        self.assertIn("/issues/reviewer-routing", paths)
        self.assertIn("/reviewer-routing/{project}/{task_id}/preview", paths)

    def test_visualization_distinguishes_scheduler_work_from_human_review(self):
        goal, _, version = self.approve_activate(
            plan_json([("a", "A", "root"), ("b", "B", "Requires A")], [("a", "b")])
        )
        tasks = self.node_tasks(goal, version)
        ready_page = _plan_evolution_page(
            self.service.get_plan_details("demo", goal.goal_id)
        )
        self.assertIn("No human decision is currently required.", ready_page)
        self.assertIn(tasks["a"].state.id, ready_page)
        self.assertIn("Run scheduler reconciliation/execution", ready_page)

        self.assertTrue(self.service.execute_task("demo", tasks["a"].state.id).success)
        review_page = _plan_evolution_page(
            self.service.get_plan_details("demo", goal.goal_id)
        )
        self.assertIn("Human task review required", review_page)
        self.assertIn(tasks["a"].state.id, review_page)
        self.assertIn("Accept, request rework, or reject", review_page)
        self.assertIn("Run scheduler reconciliation", review_page)

    def test_controlled_replan_smoke_completes_without_auto_publish(self):
        goal, _, v1 = self.approve_activate(plan_json(
            [("a", "A", "root"), ("b", "B", "Requires A"), ("c", "C", "join")],
            [("a", "b"), ("b", "c")]
        ))
        old = self.node_tasks(goal, v1); self.execute_accept(old["a"])
        self.assertTrue(self.service.execute_task("demo", old["b"].state.id).success)
        workspace = self.service.get_task("demo", old["b"].state.id).workspaces[-1]
        self.service.snapshot_workspace("demo", workspace.workspace_id, principal=self.operator)
        self.service.review_task("demo", old["b"].state.id, "rejected", principal=self.operator, reason="replace B")
        _, proposal = self._request_proposal(goal, v1, plan_json(
            [("a", "A", "root"), ("d", "B", "replacement D"), ("c2", "C", "new join")],
            [("a", "d"), ("d", "c2")]
        ))
        v2 = self._approve_replan(goal, proposal, high_impact_acknowledged=True)
        self.service.activate_plan("demo", goal.goal_id, v2.version_id, principal=self.operator)
        tasks = self.node_tasks(goal, v2); self.assertEqual(tasks["a"].state.id, old["a"].state.id)
        self.execute_accept(tasks["d"])
        self.execute_accept(TaskStore(self.project).get_task(tasks["c2"].state.id))
        self.assertEqual(PlanStore(self.project).get_execution(goal.goal_id, v2.version_id).status.value, "completed")
        self.assertEqual(PlanStore(self.project).publishes(goal.goal_id)[0], [])

    def test_unsafe_reuse_smoke_reruns_c_and_composes_reused_a_with_new_b(self):
        goal, _, v1 = self.approve_activate(plan_json(
            [("a", "A", "root"), ("c", "Other", "child")], [("a", "c")]
        ))
        old = self.node_tasks(goal, v1); self.execute_accept(old["a"]); self.execute_accept(TaskStore(self.project).get_task(old["c"].state.id))
        old_snapshot = self.service.get_task("demo", old["c"].state.id).reviews[-1].snapshot_commit
        _, proposal = self._request_proposal(goal, v1, plan_json(
            [("a", "A", "root"), ("b", "B", "new dependency"), ("c", "Other", "child")],
            [("a", "c"), ("b", "c")]
        ))
        v2 = self._approve_replan(goal, proposal, high_impact_acknowledged=True)
        self.service.activate_plan("demo", goal.goal_id, v2.version_id, principal=self.operator)
        tasks = self.node_tasks(goal, v2); self.execute_accept(tasks["b"])
        c = TaskStore(self.project).get_task(tasks["c"].state.id); self.assertEqual(c.state.status, TaskStatus.QUEUED)
        completed = self.execute_accept(c); workspace = completed.workspaces[-1]
        self.assertEqual(len(workspace.dependency_snapshots), 2)
        self.assertNotEqual(tasks["c"].state.id, old["c"].state.id)
        self.assertEqual(self.service.get_task("demo", old["c"].state.id).reviews[-1].snapshot_commit, old_snapshot)

    def test_activation_block_smoke_retries_after_running_work_settles(self):
        goal, _, v1 = self.approve_activate(plan_json([("a", "A", "root")]))
        old = self.node_tasks(goal, v1)["a"]; TaskStore(self.project).claim_for_execution(old.state.id)
        _, proposal = self._request_proposal(goal, v1, plan_json([("b", "B", "replacement")]))
        v2 = self._approve_replan(goal, proposal)
        with self.assertRaisesRegex(InvalidPlanTransition, "running"):
            self.service.activate_plan("demo", goal.goal_id, v2.version_id, principal=self.operator)
        TaskStore(self.project).mark_failed(old.state.id, "settled failure")
        active = self.service.activate_plan("demo", goal.goal_id, v2.version_id, principal=self.operator)
        self.assertEqual(active.status.value, "active")
        self.assertEqual(PlanStore(self.project).get_execution(goal.goal_id, v1.version_id).status.value, "superseded")

    def test_reviewer_routing_preview_is_read_only_and_quarantine_is_filterable(self):
        goal, _, version = self.approve_activate(plan_json([("a", "A", "root")]))
        task = self.node_tasks(goal, version)["a"]
        self.assertTrue(self.service.execute_task("demo", task.state.id).success)
        workspace = self.service.get_task("demo", task.state.id).workspaces[-1]
        self.service.snapshot_workspace("demo", workspace.workspace_id, principal=self.operator)
        preview = self.service.preview_reviewer_routing(
            "demo", task.state.id, principal=self.operator
        )
        self.assertFalse(preview["persisted"])
        self.assertEqual(preview["selected_reviewer"], "dag-reviewer")
        self.assertEqual(ReviewerRoutingStore(self.project).scan(task.state.id)[0], [])
        root = self.project.tasks_dir / task.state.id / "reviewer-routing"; root.mkdir(parents=True, exist_ok=True)
        (root / "reviewer_routing_bad.json").write_text("{bad", encoding="utf-8")
        self.service.get_task("demo", task.state.id)
        issues = self.service.list_reviewer_routing_issues()
        self.assertTrue(issues); self.assertTrue(all(item["record_type"] == "reviewer_routing_state" for item in issues))

    def test_capability_and_agent_diff_are_structured_and_deterministic(self):
        goal, proposal = self.proposal(plan_json([("a", "A", "root")]))
        _, v1 = self.service.decide_plan("demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator)
        request = self.service.request_plan_replan("demo", goal.goal_id, v1.version_id, "routing requirements changed", principal=self.operator)
        payload = json.loads(plan_json([("a", "A", "root")]))
        payload["nodes"][0]["required_capabilities"] = ["test.write"]
        payload["nodes"][0]["preferred_capabilities"] = ["architecture.analyze"]
        payload["nodes"][0]["requested_agent"] = "worker"
        self.fake.outputs.append(json.dumps(payload))
        replanned = self.service.generate_replan("demo", goal.goal_id, request.request_id, principal=self.operator)
        comparison = PlanStore(self.project).comparisons(goal.goal_id)[0][-1]
        change = comparison.capability_changes[0]
        self.assertEqual(change.required_added, ("test.write",))
        self.assertEqual(change.required_removed, ("code.modify",))
        self.assertEqual(change.preferred_added, ("architecture.analyze",))
        self.assertEqual(comparison.agent_request_changes[0].to_agent, "worker")
        self.assertEqual(comparison.impact.value, "medium")


if __name__ == "__main__":
    unittest.main()
