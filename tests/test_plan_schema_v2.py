import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fakes import FakeAdapter
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.models import TaskStatus
from virtuoso.core.planning import (
    AdvisoryPlanner,
    Epic,
    Goal,
    PlanProposalStatus,
    parse_plan_output,
)
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.validation import ValidationCheck, ValidationPipeline, ValidationProfile
from virtuoso.planners.registry import PlannerDefinition, PlannerRegistry
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore


def v1_plan_json():
    return json.dumps({
        "schema_version": 1,
        "summary": "Legacy plan",
        "confidence": 1.0,
        "nodes": [{
            "node_key": "legacy",
            "title": "Legacy",
            "description": "Legacy task",
            "required_capabilities": ["code.modify"],
            "preferred_capabilities": [],
            "requested_agent": "auto",
        }],
        "edges": [],
    })


def v2_plan_json(*, expectation="unit", priority=50, execution_kind="task"):
    return json.dumps({
        "schema_version": 2,
        "summary": "Schema-v2 plan",
        "confidence": 0.9,
        "epics": [{
            "epic_key": "foundation",
            "title": "Foundation",
            "description": "Core project foundation",
            "display_order": 10,
            "metadata": {"area": "core"},
        }],
        "nodes": [{
            "node_key": "skeleton",
            "epic_key": "foundation",
            "title": "Skeleton",
            "description": "Create the backend skeleton",
            "execution_kind": execution_kind,
            "required_capabilities": ["code.modify"],
            "preferred_capabilities": ["test.write"],
            "requested_agent": "auto",
            "validation_expectations": [expectation],
            "priority": priority,
            "metadata": {"risk": "low"},
        }],
        "edges": [],
    })


class OutputPlanner(AdvisoryPlanner):
    name = "fake"
    version = "1"

    def __init__(self, outputs):
        self.outputs = list(outputs)

    def plan(self, context):
        value = self.outputs.pop(0)
        if callable(value):
            return value(context)
        return parse_plan_output(value, context, planner=self.name, planner_version=self.version)


class PlanSchemaV2Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        agent = AgentDefinition(
            "worker", "tests.fakes:FakeAdapter", "Worker", True, "fake", 5,
            capabilities=(AgentTaskCapability.CODE_MODIFY, AgentTaskCapability.TEST_WRITE),
        )
        agents = AgentRegistry([agent], default_agent="worker")
        agents.register_instance(agent, FakeAdapter("worker", []))
        definition = PlannerDefinition(
            "fake", "virtuoso.planners.cli:ConfiguredCliAdvisoryPlanner", True,
            "fake", ("{prompt}",), 2, "1",
        )
        self.planner = OutputPlanner([])
        planners = PlannerRegistry([definition], default_planner="fake")
        planners.register_instance(definition, self.planner)
        profile = ValidationProfile(
            "default",
            [ValidationCheck("unit", [sys.executable, "-c", "pass"], 5, True, "task_workspace", {})],
        )
        pipeline = ValidationPipeline(profile, object())
        self.service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=agents,
            planner_registry=planners,
            validation_pipeline=pipeline,
            event_outbox_retry_seconds=0,
        )
        from virtuoso.core.authorization import Principal
        self.operator = Principal.local_operator()

    def tearDown(self):
        self.temp.cleanup()

    def generate(self, output=v2_plan_json()):
        goal = self.service.create_goal(
            "demo", "Warehouse backend", "Build auth and inventory", principal=self.operator,
        )
        self.planner.outputs.append(output)
        return goal, self.service.generate_plan("demo", goal.goal_id, principal=self.operator)

    def constructed(self, mutator):
        def build(context):
            proposal = parse_plan_output(
                v2_plan_json(), context, planner="fake", planner_version="1",
            )
            return mutator(proposal)
        return self.generate(build)

    def test_schema_v2_proposal_round_trip_is_stable(self):
        goal, proposal = self.generate()
        stored = PlanStore(self.project).get_proposal(goal.goal_id, proposal.plan_id)
        self.assertEqual(stored.to_dict(), proposal.to_dict())
        self.assertEqual(stored.schema_version, 2)
        self.assertEqual(len(stored.epics), 1)
        self.assertEqual(stored.nodes[0].epic_id, stored.epics[0].epic_id)

    def test_duplicate_epic_key_is_rejected(self):
        def duplicate(proposal):
            epic = proposal.epics[0]
            return replace(proposal, epics=(epic, replace(epic, epic_id="epic_" + "b" * 32)))
        _, proposal = self.constructed(duplicate)
        self.assertEqual(proposal.status, PlanProposalStatus.FAILED)
        self.assertIn("epic", proposal.failure_reason.lower())

    def test_missing_epic_reference_is_rejected(self):
        _, proposal = self.constructed(
            lambda proposal: replace(
                proposal,
                nodes=(replace(proposal.nodes[0], epic_id="epic_" + "f" * 32),),
            )
        )
        self.assertEqual(proposal.status, PlanProposalStatus.FAILED)

    def test_unsupported_execution_kind_is_rejected(self):
        _, proposal = self.constructed(
            lambda proposal: replace(
                proposal,
                nodes=(replace(proposal.nodes[0], execution_kind="shell"),),
            )
        )
        self.assertEqual(proposal.status, PlanProposalStatus.FAILED)

    def test_unknown_validation_expectation_is_rejected(self):
        _, proposal = self.constructed(
            lambda proposal: replace(
                proposal,
                nodes=(replace(proposal.nodes[0], validation_expectations=("arbitrary-shell",)),),
            )
        )
        self.assertEqual(proposal.status, PlanProposalStatus.FAILED)

    def test_priority_bounds_are_rejected(self):
        for priority in (-1, 101, True):
            with self.subTest(priority=priority):
                _, proposal = self.constructed(
                    lambda proposal, priority=priority: replace(
                        proposal,
                        nodes=(replace(proposal.nodes[0], priority=priority),),
                    )
                )
                self.assertEqual(proposal.status, PlanProposalStatus.FAILED)

    def test_objective_fingerprint_mismatch_blocks_approval_without_tasks(self):
        goal, proposal = self.generate()
        store = PlanStore(self.project)
        self.assertEqual(goal.revision, 1)
        revised = store.update_goal(store.get_goal(goal.goal_id).revise(description="Changed objective"))
        self.assertEqual(revised.revision, 2)
        self.assertNotEqual(revised.source_request_fingerprint, goal.source_request_fingerprint)
        with self.assertRaisesRegex(ValueError, "objective"):
            self.service.decide_plan("demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])
        self.assertEqual(store.get_proposal(goal.goal_id, proposal.plan_id).status, PlanProposalStatus.GENERATED)
        self.assertEqual(store.decisions(goal.goal_id)[0], [])

    def test_routing_and_workflow_policy_mismatch_block_approval(self):
        goal, proposal = self.generate()
        routing = self.project.project_ai_dir / "routing.json"
        routing.write_text(json.dumps({
            "schema_version": 1,
            "required_capabilities": [],
            "preferred_capabilities": [],
            "preferred_agents": ["worker"],
            "excluded_agents": [],
        }))
        with self.assertRaisesRegex(ValueError, "routing"):
            self.service.decide_plan("demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator)

        goal, proposal = self.generate()
        original = self.service.plan_service.policy_service.resolve
        self.service.plan_service.policy_service.resolve = lambda project: replace(
            original(project), fingerprint="sha256:" + "c" * 64,
        )
        with self.assertRaisesRegex(ValueError, "workflow"):
            self.service.decide_plan("demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator)

    def test_planner_context_and_validation_fingerprint_mismatch_are_rejected(self):
        _, proposal = self.constructed(
            lambda proposal: replace(
                proposal, planner_context_fingerprint="sha256:" + "d" * 64,
            )
        )
        self.assertEqual(proposal.status, PlanProposalStatus.FAILED)

        goal, proposal = self.generate()
        self.service.plan_service.validation_profile_fingerprint = "sha256:" + "e" * 64
        with self.assertRaisesRegex(ValueError, "validation"):
            self.service.decide_plan("demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator)

    def test_legacy_schema_v1_records_load_without_rewrite_and_remain_usable(self):
        store = PlanStore(self.project)
        goal_id = "goal_" + "1" * 32
        path = self.project.ai_dir / "goals" / goal_id / "goal.json"
        path.parent.mkdir(parents=True)
        legacy = {
            "schema_version": 1,
            "goal_id": goal_id,
            "project": "demo",
            "title": "Legacy",
            "description": "Legacy objective",
            "created_by": "operator:local",
            "created_at": "2026-01-01T00:00:00+00:00",
            "status": "open",
        }
        path.write_text(json.dumps(legacy, sort_keys=True))
        before = path.read_bytes()
        loaded = store.get_goal(goal_id)
        self.assertEqual(loaded.revision, 1)
        self.assertEqual(loaded.source_request, "Legacy objective")
        self.assertEqual(path.read_bytes(), before)

        goal, proposal = self.generate(v1_plan_json())
        proposal_path = self.project.ai_dir / "goals" / goal.goal_id / "plans" / f"{proposal.plan_id}.json"
        proposal_before = proposal_path.read_bytes()
        self.assertEqual(store.get_proposal(goal.goal_id, proposal.plan_id).schema_version, 1)
        self.assertEqual(proposal_path.read_bytes(), proposal_before)
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator,
        )
        version_path = self.project.ai_dir / "goals" / goal.goal_id / "approved" / f"{version.version_id}.json"
        version_before = version_path.read_bytes()
        self.assertEqual(store.get_version(goal.goal_id, version.version_id).schema_version, 1)
        self.assertEqual(version_path.read_bytes(), version_before)
        self.service.activate_plan("demo", goal.goal_id, version.version_id, principal=self.operator)
        tasks = TaskStore(self.project).scan_tasks()[0]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].state.status, TaskStatus.QUEUED)
        goals, issues = store.scan_goals()
        self.assertFalse(issues)
        self.assertEqual({item.schema_version for item in goals}, {1, 2})

    def test_approved_schema_v2_version_preserves_immutable_graph_and_fingerprints(self):
        goal, proposal = self.generate()
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator,
        )
        self.assertEqual(version.epics, proposal.epics)
        self.assertEqual(version.nodes, proposal.nodes)
        self.assertEqual(version.edges, proposal.edges)
        path = self.project.ai_dir / "goals" / goal.goal_id / "approved" / f"{version.version_id}.json"
        before = path.read_bytes()
        with self.assertRaises(TypeError):
            proposal.epics[0].metadata["area"] = "changed"
        with self.assertRaises(TypeError):
            version.nodes[0].metadata["risk"] = "changed"
        stored = PlanStore(self.project).get_version(goal.goal_id, version.version_id)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(stored.epics[0].metadata["area"], "core")
        self.assertEqual(stored.nodes[0].metadata["risk"], "low")
        self.assertEqual(stored.objective_revision, 1)
        self.assertEqual(stored.planner_context_fingerprint, proposal.planner_context_fingerprint)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])
        self.service.activate_plan("demo", goal.goal_id, version.version_id, principal=self.operator)
        tasks = TaskStore(self.project).scan_tasks()[0]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].state.status, TaskStatus.QUEUED)

    def test_modified_schema_v2_approval_rebinds_operator_epics_immutably(self):
        goal, proposal = self.generate()
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "modified", principal=self.operator,
            modified_output=v2_plan_json(priority=75),
        )
        self.assertEqual(version.schema_version, 2)
        self.assertEqual(version.planner, "operator")
        self.assertEqual(version.planner_version, "human")
        self.assertEqual(version.nodes[0].priority, 75)
        self.assertEqual(version.nodes[0].epic_id, version.epics[0].epic_id)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_schema_v2_generation_never_creates_tasks(self):
        _, proposal = self.generate()
        self.assertEqual(proposal.status, PlanProposalStatus.GENERATED)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])


if __name__ == "__main__":
    unittest.main()
