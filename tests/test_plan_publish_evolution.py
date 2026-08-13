import unittest

import test_plan_publish as publish_tests
import test_planner_dag as dag_tests
from virtuoso.core.plan_publish import InvalidPlanPublishTransition
from virtuoso.storage.plan_store import PlanStore
from virtuoso.core.plan_publish import PlanPublishService

plan_json = dag_tests.plan_json


class PlanPublishEvolutionTests(unittest.TestCase):
    def setUp(self):
        dag_tests.PlannerDagTests.setUp(self)
        self.publisher = publish_tests.GitPublishManager(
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
    node_tasks = publish_tests.PlanPublishTests.node_tasks
    execute_accept = publish_tests.PlanPublishTests.execute_accept
    completed_dag = publish_tests.PlanPublishTests.completed_dag
    ready_integration = publish_tests.PlanPublishTests.ready_integration
    ready_publish = publish_tests.PlanPublishTests.ready_publish

    def _same_graph_replan(self, goal, version):
        request = self.service.request_plan_replan(
            "demo", goal.goal_id, version.version_id, "continue with immutable v2",
            principal=self.operator,
        )
        self.fake.outputs.append(plan_json(
            [("a", "A", "root A"), ("b", "B", "root B"), ("c", "C", "join")],
            [("a", "c"), ("b", "c")],
        ))
        proposal = self.service.generate_replan(
            "demo", goal.goal_id, request.request_id, principal=self.operator
        )
        _, v2 = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator
        )
        self.service.activate_plan("demo", goal.goal_id, v2.version_id, principal=self.operator)
        return v2

    def test_activated_v2_supersedes_unpublished_v1_publish_proposal(self):
        goal, v1, _, _, ready = self.ready_publish()
        self._same_graph_replan(goal, v1)
        stale = PlanStore(self.project).get_publish(goal.goal_id, ready.publish_id)
        self.assertEqual(stale.status.value, "superseded")
        with self.assertRaisesRegex(InvalidPlanPublishTransition, "superseded"):
            self.service.publish_plan("demo", goal.goal_id, ready.publish_id, principal=self.operator)

    def test_published_v1_history_and_merge_provenance_remain_immutable(self):
        goal, v1, _, integration, ready = self.ready_publish()
        published = self.service.publish_plan(
            "demo", goal.goal_id, ready.publish_id, principal=self.operator
        )
        original = published.to_dict(); integration_before = integration.to_dict()
        self._same_graph_replan(goal, v1)
        store = PlanStore(self.project)
        self.assertEqual(store.get_publish(goal.goal_id, ready.publish_id).to_dict(), original)
        self.assertEqual(store.get_integration(goal.goal_id, integration.integration_id).to_dict(), integration_before)


if __name__ == "__main__":
    unittest.main()
