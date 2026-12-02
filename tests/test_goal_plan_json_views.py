"""Goal list and plan summary JSON views for the desktop (#88 P1-3)."""

import json
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

import test_planner_dag as dag
import virtuoso.gateways.web as web_module
from virtuoso.configuration import Settings
from virtuoso.core.authorization import AuthorizationDenied
from web_legacy_fixture import legacy_create_app as create_app

SECRET = "ghp_" + "G" * 36


class GoalPlanJsonViewTests(unittest.TestCase):
    setUp = dag.PlannerDagTests.setUp
    tearDown = dag.PlannerDagTests.tearDown
    endpoint = staticmethod(dag.PlannerDagTests.endpoint)
    proposal = dag.PlannerDagTests.proposal

    def _app(self):
        settings = Settings(
            repository_root=self.root, projects_root=self.projects,
            agent_config=self.root / "agents.json", plugin_root=self.root / "plugins",
            telegram_token="x", allowed_user_id=1,
        )
        return create_app(settings=settings, service=self.service)

    def test_summary_follows_the_plan_lifecycle_without_raw_plans(self):
        app = self._app()
        goals_view = self.endpoint(app, "/projects/{project}/goals.json")
        summary_view = self.endpoint(app, "/goals/{project}/{goal_id}/summary.json")
        self.assertEqual(
            goals_view("demo"),
            {"goals": [], "truncated": False, "can_create": True, "planners": ["fake"]},
        )

        goal, proposal = self.proposal(
            dag.plan_json([("a", "Design", "design"), ("b", "Build", "build")], [("a", "b")])
        )
        listed = goals_view("demo")["goals"]
        self.assertEqual([item["goal_id"] for item in listed], [goal.goal_id])
        self.assertEqual((listed[0]["title"], listed[0]["status"]), ("Build feature", "open"))

        summary = summary_view("demo", goal.goal_id)
        self.assertEqual((summary["can_generate"], summary["planners"]), (True, ["fake"]))
        self.assertEqual(summary["objective"], "Implement the approved DAG safely")
        self.assertEqual(summary["versions"], [])
        pending = summary["proposals"][0]
        self.assertEqual((pending["plan_id"], pending["status"], pending["decision"]), (proposal.plan_id, "generated", None))
        self.assertEqual((pending["node_count"], pending["edge_count"]), (2, 1))

        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator
        )
        summary = summary_view("demo", goal.goal_id)
        self.assertEqual(summary["proposals"][0]["decision"], "approved")
        approved = summary["versions"][0]
        self.assertEqual((approved["version_id"], approved["execution_status"]), (version.version_id, "approved"))
        self.assertTrue(all(node["task_id"] is None for node in approved["nodes"]))

        self.service.activate_plan("demo", goal.goal_id, version.version_id, principal=self.operator)
        active = summary_view("demo", goal.goal_id)["versions"][0]
        self.assertEqual(active["execution_status"], "active")
        by_key = {node["node_key"]: node for node in active["nodes"]}
        self.assertTrue(by_key["a"]["task_id"])
        # Dependencies are shown by node key, not internal node id.
        self.assertEqual(by_key["b"]["depends_on"], ["a"])

        request = self.service.request_plan_replan(
            "demo", goal.goal_id, version.version_id, "scope changed", principal=self.operator
        )
        self.fake.outputs.append(dag.plan_json([("a", "Design", "design"), ("c", "Ship", "ship")], [("a", "c")]))
        replanned = self.service.generate_replan("demo", goal.goal_id, request.request_id, principal=self.operator)
        summary = summary_view("demo", goal.goal_id)
        replan = summary["replan_requests"][0]
        self.assertEqual(replan["reason"], "scope changed")
        self.assertTrue(replan["source_is_current"])
        self.assertEqual(replan["generated_plan_ids"], [replanned.plan_id])
        comparison = summary["comparisons"][0]
        self.assertEqual(comparison["from_version"], version.version_id)
        self.assertGreaterEqual(comparison["added_nodes"] + comparison["removed_nodes"], 1)

        encoded = json.dumps(summary)
        for raw in ("source_request", "fingerprint", "planner_context", "metadata", "description", "nodes_raw"):
            self.assertNotIn(raw, encoded)

    def test_activate_and_cancel_flags_match_what_the_daemon_accepts(self):
        app = self._app()
        summary_view = self.endpoint(app, "/goals/{project}/{goal_id}/summary.json")
        goal, proposal = self.proposal(dag.plan_json([("a", "Design", "design")]))
        self.assertTrue(summary_view("demo", goal.goal_id)["can_execute"])
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator
        )
        approved = summary_view("demo", goal.goal_id)["versions"][0]
        self.assertEqual((approved["can_activate"], approved["can_cancel"], approved["active_node_count"]), (True, True, 0))

        self.service.activate_plan("demo", goal.goal_id, version.version_id, principal=self.operator)
        active = summary_view("demo", goal.goal_id)["versions"][0]
        self.assertEqual((active["execution_status"], active["can_activate"], active["can_cancel"]), ("active", False, True))

        self.service.cancel_plan("demo", goal.goal_id, version.version_id, principal=self.operator)
        summary = summary_view("demo", goal.goal_id)
        cancelled = summary["versions"][0]
        self.assertEqual((cancelled["execution_status"], cancelled["can_activate"], cancelled["can_cancel"]), ("cancelled", False, False))
        self.assertEqual(summary["status"], "cancelled")

    def test_running_nodes_or_missing_operator_rights_block_execution_actions(self):
        version = {"version_id": "v1", "version": 1, "execution": {"status": "active"},
                   "nodes": [{"node_id": "n1", "node_key": "a", "derived_status": "running"},
                             {"node_id": "n2", "node_key": "b", "derived_status": "retry_wait"}]}
        view = web_module._plan_summary_view({"versions": [version]}, can_execute=True)["versions"][0]
        self.assertEqual((view["active_node_count"], view["can_cancel"], view["can_activate"]), (2, False, False))
        approved = dict(version, execution={"status": "approved"}, nodes=[])
        self.assertTrue(web_module._plan_summary_view({"versions": [approved]}, can_execute=True)["versions"][0]["can_activate"])
        view = web_module._plan_summary_view({"versions": [approved]}, can_execute=False)
        self.assertEqual((view["can_execute"], view["versions"][0]["can_activate"], view["versions"][0]["can_cancel"]), (False, False, False))

        from virtuoso.core.authorization import Capability
        app = self._app()
        goal, _ = self.proposal(dag.plan_json([("a", "Design", "design")]))
        real_can = self.service.can
        with patch.object(
            self.service, "can",
            side_effect=lambda principal, capability, *rest: capability != Capability.PLAN_EXECUTE
            and real_can(principal, capability, *rest),
        ):
            summary = self.endpoint(app, "/goals/{project}/{goal_id}/summary.json")("demo", goal.goal_id)
        self.assertFalse(summary["can_execute"])

    def test_views_hide_actions_without_plan_generate(self):
        from virtuoso.core.authorization import Capability
        app = self._app()
        goal, _ = self.proposal(dag.plan_json([("a", "Design", "design")]))
        real_can = self.service.can
        with patch.object(
            self.service, "can",
            side_effect=lambda principal, capability, *rest: capability != Capability.PLAN_GENERATE
            and real_can(principal, capability, *rest),
        ):
            listed = self.endpoint(app, "/projects/{project}/goals.json")("demo")
            summary = self.endpoint(app, "/goals/{project}/{goal_id}/summary.json")("demo", goal.goal_id)
        self.assertEqual((listed["can_create"], listed["planners"]), (False, []))
        self.assertEqual((summary["can_generate"], summary["planners"]), (False, []))

    def test_replan_request_on_an_old_version_is_not_current(self):
        details = {
            "goal": {"goal_id": "g"},
            "versions": [{"version_id": "v1", "version": 1}, {"version_id": "v2", "version": 2}],
            "proposals": [
                {"plan_id": "p_ok", "status": "generated", "replan_request_id": "r1"},
                {"plan_id": "p_bad", "status": "failed", "replan_request_id": "r1"},
            ],
            "replan_requests": [
                {"request_id": "r1", "source_plan_version": "v1"},
                {"request_id": "r2", "source_plan_version": "v2"},
            ],
        }
        replans = web_module._plan_summary_view(details)["replan_requests"]
        self.assertEqual([item["source_is_current"] for item in replans], [False, True])
        # Only usable proposals count as generated for the request.
        self.assertEqual([item["generated_plan_ids"] for item in replans], [["p_ok"], []])
        self.assertFalse(web_module._plan_summary_view({"replan_requests": [{"request_id": "r"}]})["replan_requests"][0]["source_is_current"])

    def test_views_map_refusals_to_http_status(self):
        app = self._app()
        goals_view = self.endpoint(app, "/projects/{project}/goals.json")
        summary_view = self.endpoint(app, "/goals/{project}/{goal_id}/summary.json")
        cases = (
            (goals_view, ("demo",), "list_goals", AuthorizationDenied(MagicMock()), 403),
            (goals_view, ("demo",), "list_goals", ValueError("Invalid project name"), 404),
            (summary_view, ("demo", "goal_x"), "get_plan_details", AuthorizationDenied(MagicMock()), 403),
            (summary_view, ("demo", "goal_x"), "get_plan_details", FileNotFoundError("goal_x"), 404),
            (summary_view, ("demo", "goal_x"), "get_plan_details", KeyError("goal_x"), 404),
        )
        for view, args, method, error, status in cases:
            with self.subTest(method=method, status=status):
                with patch.object(self.service, method, side_effect=error):
                    with self.assertRaises(HTTPException) as raised:
                        view(*args)
                self.assertEqual(raised.exception.status_code, status)

    def test_views_redact_and_bound_agent_text(self):
        goals = []
        for index in range(web_module.PLAN_GOAL_LIST_LIMIT + 5):
            goal = MagicMock()
            goal.to_dict.return_value = {
                "goal_id": f"goal_{index:03d}", "title": f"{SECRET} {index}", "status": "open",
                "created_at": f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}Z",
            }
            goals.append(goal)
        listed = web_module._goal_list_view(goals)
        self.assertTrue(listed["truncated"])
        self.assertEqual(len(listed["goals"]), web_module.PLAN_GOAL_LIST_LIMIT)
        self.assertEqual(listed["goals"][0]["goal_id"], f"goal_{web_module.PLAN_GOAL_LIST_LIMIT + 4:03d}")
        self.assertNotIn(SECRET, json.dumps(listed))

        nodes = [
            {"node_id": f"n{i}", "node_key": f"k{i}", "title": SECRET, "derived_status": "ready",
             "depends_on": [f"n{i - 1}"] if i else [], "description": "raw"}
            for i in range(web_module.PLAN_NODE_LIMIT + 3)
        ]
        details = {
            "goal": {"goal_id": "g", "project": "demo", "title": SECRET, "revision": 2},
            "objective": "o" * 9000 + SECRET,
            "derived_status": "active",
            "decisions": [{"plan_id": "p21", "status": "rejected"}],
            "proposals": [
                {"plan_id": f"p{i}", "summary": SECRET, "confidence": 0.5, "quality_warnings": ["w"] * 50,
                 "failure_reason": SECRET, "nodes": [{}], "edges": []}
                for i in range(web_module.PLAN_LIST_LIMIT + 2)
            ],
            "versions": [{"version_id": "v1", "version": 1, "summary": SECRET, "nodes": nodes,
                          "execution": {"status": "blocked", "failure_reason": SECRET}}],
            "comparisons": [{"comparison_id": "c1", "impact": "high", "accepted_node_changes": ["x"]}],
            "replan_requests": [{"request_id": "r1", "reason": SECRET}],
            "issues": ["bad"],
        }
        summary = web_module._plan_summary_view(details)
        self.assertNotIn(SECRET, json.dumps(summary))
        self.assertEqual(len(summary["objective"]), web_module.PLAN_OBJECTIVE_LIMIT)
        self.assertEqual(len(summary["proposals"]), web_module.PLAN_LIST_LIMIT)
        # The newest proposals are kept, each with its decision.
        self.assertEqual(summary["proposals"][-1]["plan_id"], f"p{web_module.PLAN_LIST_LIMIT + 1}")
        self.assertEqual(summary["proposals"][-1]["decision"], "rejected")
        self.assertIsNone(summary["proposals"][0]["decision"])
        self.assertEqual(len(summary["proposals"][0]["warnings"]), web_module.PLAN_LIST_LIMIT)
        version = summary["versions"][0]
        self.assertEqual((version["node_count"], len(version["nodes"])), (web_module.PLAN_NODE_LIMIT + 3, web_module.PLAN_NODE_LIMIT))
        self.assertEqual(version["nodes"][1]["depends_on"], ["k0"])
        self.assertNotIn("description", version["nodes"][0])
        self.assertEqual(summary["comparisons"][0]["accepted_node_changes"], 1)
        self.assertEqual((summary["issue_count"], summary["revision"], summary["status"]), (1, 2, "active"))


if __name__ == "__main__":
    unittest.main()
