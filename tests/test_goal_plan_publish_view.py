"""Plan integration / publish steps in the desktop plan summary (#88 P1-3)."""

import unittest
from unittest.mock import MagicMock, patch

import test_plan_publish as publish_tests
import test_planner_dag as dag
import virtuoso.gateways.web as web_module
from virtuoso.configuration import Settings
from virtuoso.core.authorization import Capability
from web_legacy_fixture import legacy_create_app as create_app

SECRET = "ghp_" + "G" * 36


class PlanPublishSummaryTests(unittest.TestCase):
    def setUp(self):
        dag.PlannerDagTests.setUp(self)
        self.publisher = publish_tests.GitPublishManager(
            self.projects, self.projects / ".virtuoso" / "integration"
        )
        self.service.plan_publish_service = publish_tests.PlanPublishService(
            projects_root=self.projects,
            integration_root=self.projects / ".virtuoso" / "integration",
            vcs=self.publisher,
            validation_pipeline=self.service.validation_pipeline,
            authorization=self.service.authorization,
            dispatcher_factory=self.service._dispatcher,
        )

    tearDown = dag.PlannerDagTests.tearDown
    endpoint = staticmethod(dag.PlannerDagTests.endpoint)
    proposal = dag.PlannerDagTests.proposal
    approve_activate = dag.PlannerDagTests.approve_activate
    node_tasks = publish_tests.PlanPublishTests.node_tasks
    execute_accept = publish_tests.PlanPublishTests.execute_accept
    completed_dag = publish_tests.PlanPublishTests.completed_dag

    def _summary(self, goal_id):
        settings = Settings(
            repository_root=self.root, projects_root=self.projects,
            agent_config=self.root / "agents.json", plugin_root=self.root / "plugins",
            telegram_token="x", allowed_user_id=1,
        )
        app = create_app(settings=settings, service=self.service)
        return self.endpoint(app, "/goals/{project}/{goal_id}/summary.json")("demo", goal_id)

    def test_each_step_is_offered_exactly_when_the_daemon_accepts_it(self):
        goal, version, _ = self.completed_dag()
        summary = self._summary(goal.goal_id)
        publish = summary["plan_publish"]
        self.assertEqual((publish["available"], publish["policy_allows"], publish["can_propose"]), (True, True, True))
        self.assertTrue(summary["versions"][-1]["can_integrate"])

        integration = self.service.create_plan_integration(
            "demo", goal.goal_id, version.version_id, principal=self.operator
        )
        item = self._summary(goal.goal_id)["plan_publish"]["integrations"][0]
        self.assertEqual(item["status"], "composed")
        self.assertEqual((item["can_validate"], item["can_propose_publish"]), (True, False))

        self.service.validate_plan_integration("demo", goal.goal_id, integration.integration_id, principal=self.operator)
        item = self._summary(goal.goal_id)["plan_publish"]["integrations"][0]
        self.assertEqual((item["status"], item["can_propose_publish"]), ("ready", True))
        self.assertEqual(len(item["integration_commit"]), 12)

        proposal = self.service.create_plan_publish_proposal(
            "demo", goal.goal_id, integration.integration_id, principal=self.operator
        )
        publish = self._summary(goal.goal_id)["plan_publish"]
        self.assertFalse(publish["integrations"][0]["can_propose_publish"])  # one open proposal per integration
        item = publish["publishes"][0]
        self.assertEqual((item["status"], item["can_preflight"], item["can_publish"]), ("proposed", True, False))

        self.service.preflight_plan_publish("demo", goal.goal_id, proposal.publish_id, principal=self.operator)
        item = self._summary(goal.goal_id)["plan_publish"]["publishes"][0]
        self.assertEqual((item["status"], item["can_publish"]), ("ready", True))

        self.service.publish_plan("demo", goal.goal_id, proposal.publish_id, principal=self.operator)
        item = self._summary(goal.goal_id)["plan_publish"]["publishes"][0]
        self.assertEqual((item["status"], item["can_preflight"], item["can_publish"]), ("published", False, False))
        self.assertTrue(item["merge_commit"])

    def test_rights_and_policy_turn_steps_off(self):
        goal, _, _ = self.completed_dag()
        real_can = self.service.can
        with patch.object(
            self.service, "can",
            side_effect=lambda principal, capability, *rest: capability != Capability.PLAN_PUBLISH_PROPOSE
            and real_can(principal, capability, *rest),
        ):
            summary = self._summary(goal.goal_id)
        self.assertFalse(summary["plan_publish"]["can_propose"])
        self.assertFalse(summary["versions"][-1]["can_integrate"])

        denied = MagicMock(allowed=False)
        with patch.object(self.service.policy_service, "explain", return_value=denied) as explain:
            self.assertFalse(self._summary(goal.goal_id)["plan_publish"]["policy_allows"])
        explain.assert_called_with("demo", web_module.PLAN_PUBLISH_POLICY_RULE)

        self.service.plan_publish_service = None
        publish = self._summary(goal.goal_id)["plan_publish"]
        self.assertEqual((publish["available"], publish["integrations"], publish["publishes"]), (False, [], []))

    def test_superseded_records_and_agent_text_are_bounded(self):
        rights = {"propose": True, "preflight": True, "execute": True, "policy_allows": True}
        details = {
            "integrations": [
                {"integration_id": "i_old", "plan_version_id": "v1", "status": "ready", "integration_commit": "a" * 40},
                {"integration_id": "i_new", "plan_version_id": "v2", "status": "ready", "integration_commit": "b" * 40,
                 "failure_reason": SECRET, "integration_workspace": {"path": "/home/x"}},
            ],
            "plan_publishes": [
                {"publish_id": "p_old", "integration_id": "i_old", "plan_version_id": "v1", "status": "ready",
                 "preflight_fingerprint": "f"},
                {"publish_id": "p_new", "integration_id": "i_new", "plan_version_id": "v2", "status": "ready"},
                {"publish_id": "p_gone", "integration_id": "i_x", "plan_version_id": "v2", "status": "cancelled"},
            ],
        }
        view = web_module._plan_publish_view(details, rights, "v2")
        old, new = view["integrations"]
        self.assertEqual((old["can_validate"], old["can_propose_publish"]), (False, False))  # superseded version
        self.assertFalse(new["can_propose_publish"])  # already has an open proposal
        self.assertNotIn(SECRET, str(view))
        self.assertNotIn("integration_workspace", new)
        p_old, p_new, p_gone = view["publishes"]
        self.assertFalse(p_old["can_publish"])  # superseded version
        self.assertFalse(p_new["can_publish"])  # no preflight fingerprint
        self.assertFalse(p_gone["can_preflight"])
        self.assertEqual(web_module._plan_publish_view({}, {}, "")["available"], False)


if __name__ == "__main__":
    unittest.main()
