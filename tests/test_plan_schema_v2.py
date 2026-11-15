import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fastapi import HTTPException
from fakes import FakeAdapter
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.authorization import (
    AuthorizationService,
    Capability,
    Principal,
    PrincipalGrant,
    PrincipalSource,
    PrincipalType,
    StaticAuthorizationPolicy,
)
from virtuoso.core.models import ReviewRecord, ReviewStatus, TaskStatus
from virtuoso.core.planning import (
    AdvisoryPlanner,
    Epic,
    Goal,
    PlanProposalStatus,
    parse_plan_output,
)
from virtuoso.core.task_service import CoordinationService
from virtuoso.configuration import Settings
from virtuoso.gateways.web import _goal_rows, _plan_evolution_page
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.core.validation import ValidationCheck, ValidationPipeline, ValidationProfile
from virtuoso.planners.registry import PlannerDefinition, PlannerRegistry
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.review_store import ReviewStore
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

    def test_schema_v1_modified_approval_keeps_legacy_edit_limits(self):
        goal, proposal = self.generate(v1_plan_json())
        modified = json.loads(v1_plan_json())
        modified["nodes"][0]["description"] = "x" * 5000
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "modified",
            principal=self.operator, modified_output=json.dumps(modified),
        )
        self.assertEqual(len(version.nodes[0].description), 5000)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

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

    def test_phase_c_detail_and_graph_project_schema_v2_review_fields(self):
        payload = json.loads(v2_plan_json())
        payload["nodes"].append({
            "node_key": "api",
            "epic_key": "foundation",
            "title": "Inventory API",
            "description": "Implement the inventory API on the backend skeleton",
            "execution_kind": "task",
            "required_capabilities": ["code.modify"],
            "preferred_capabilities": ["test.write"],
            "requested_agent": "auto",
            "validation_expectations": ["unit"],
            "priority": 60,
            "metadata": {"risk": "medium"},
        })
        payload["edges"] = [{"from": "skeleton", "to": "api"}]
        goal, proposal = self.generate(json.dumps(payload))
        details = self.service.get_plan_details("demo", goal.goal_id, principal=self.operator)
        self.assertEqual(details["project_plan_id"], goal.goal_id)
        self.assertEqual(details["goal_id"], goal.goal_id)
        self.assertEqual(details["title"], goal.title)
        self.assertEqual(details["objective"], goal.description)
        self.assertEqual(details["source_request"], goal.source_request)
        self.assertEqual(details["revision"], 1)
        self.assertEqual(details["derived_status"], "awaiting_plan_approval")
        self.assertEqual(details["latest_proposal"]["plan_id"], proposal.plan_id)
        self.assertEqual(details["latest_proposal"]["planner_version"], "1")
        self.assertEqual(details["latest_proposal"]["confidence"], 0.9)
        self.assertIn("objective_fingerprint", details["latest_proposal"])
        graph = details["graph"]
        self.assertEqual(graph["schema_version"], 2)
        self.assertEqual(graph["source_type"], "proposal")
        self.assertEqual(graph["epics"][0]["epic_key"], "foundation")
        node = graph["nodes"][0]
        self.assertEqual(node["planned_task_id"], proposal.nodes[0].node_id)
        self.assertEqual(node["task_key"], "skeleton")
        self.assertEqual(node["epic"]["epic_key"], "foundation")
        self.assertEqual(node["validation_expectations"], ["unit"])
        self.assertEqual(node["priority"], 50)
        self.assertEqual(node["requested_agent"], "auto")
        self.assertTrue(node["mutation_required"])
        self.assertFalse(node["read_only"])
        self.assertIsNone(node["linked_task_id"])
        dependent = graph["nodes"][1]
        self.assertEqual(dependent["dependency_task_keys"], ["skeleton"])
        self.assertEqual(graph["edges"], [{
            "prerequisite": proposal.nodes[0].node_id,
            "prerequisite_task_key": "skeleton",
            "dependent": proposal.nodes[1].node_id,
            "dependent_task_key": "api",
            "type": "completion",
        }])
        self.assertEqual(
            graph["epics"][0]["planned_task_ids"],
            [proposal.nodes[0].node_id, proposal.nodes[1].node_id],
        )

    def test_phase_c_context_only_staleness_prevents_approval(self):
        goal, proposal = self.generate()
        self.project.conventions_path.write_text("New conventions after generation")
        with self.assertRaisesRegex(ValueError, "planner context"):
            self.service.decide_plan(
                "demo", goal.goal_id, proposal.plan_id, "approved",
                principal=self.operator,
            )
        store = PlanStore(self.project)
        self.assertEqual(store.decisions(goal.goal_id)[0], [])
        self.assertEqual(store.versions(goal.goal_id)[0], [])
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_phase_c_derived_statuses_follow_durable_plan_and_review_state(self):
        draft = self.service.create_goal(
            "demo", "Draft", "Not generated yet", principal=self.operator,
        )
        self.assertEqual(
            self.service.get_plan_details("demo", draft.goal_id)["derived_status"], "draft",
        )

        goal, proposal = self.generate()
        self.assertEqual(self.service.get_plan_details("demo", goal.goal_id)["derived_status"], "awaiting_plan_approval")
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator,
        )
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])
        self.assertEqual(self.service.get_plan_details("demo", goal.goal_id)["derived_status"], "approved")
        self.service.activate_plan("demo", goal.goal_id, version.version_id, principal=self.operator)
        active = self.service.get_plan_details("demo", goal.goal_id)
        self.assertEqual(active["derived_status"], "running")
        task_id = active["graph"]["nodes"][0]["linked_task_id"]
        tasks = TaskStore(self.project)
        tasks.update_state(task_id, TaskStatus.RUNNING)
        tasks.mark_succeeded(task_id, "done")
        self.assertEqual(self.service.get_plan_details("demo", goal.goal_id)["derived_status"], "awaiting_reviews")
        ReviewStore(self.project).create(ReviewRecord(
            1, "review_phase_c", task_id, "workspace_phase_c", 1,
            ReviewStatus.ACCEPTED, "human", self.operator.principal_id,
            "2026-01-01T00:00:00+00:00", completed_at="2026-01-01T00:00:01+00:00",
            decision="accepted",
        ))
        self.assertEqual(
            self.service.get_plan_details("demo", goal.goal_id)["derived_status"],
            "awaiting_reviews",
        )

        blocked_goal, blocked_proposal = self.generate()
        _, blocked_version = self.service.decide_plan(
            "demo", blocked_goal.goal_id, blocked_proposal.plan_id, "approved", principal=self.operator,
        )
        self.service.activate_plan("demo", blocked_goal.goal_id, blocked_version.version_id, principal=self.operator)
        blocked_details = self.service.get_plan_details("demo", blocked_goal.goal_id)
        blocked_task = blocked_details["graph"]["nodes"][0]["linked_task_id"]
        TaskStore(self.project).mark_blocked(blocked_task, "permanent failure")
        self.assertEqual(self.service.get_plan_details("demo", blocked_goal.goal_id)["derived_status"], "blocked")

    def test_phase_c_approval_preserves_evidence_and_never_materializes(self):
        goal, proposal = self.generate()
        before = PlanStore(self.project).get_proposal(goal.goal_id, proposal.plan_id).to_dict()
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved",
            principal=self.operator, reason="reviewed",
        )
        self.assertEqual(version.confidence, proposal.confidence)
        self.assertEqual(version.quality_warnings, proposal.quality_warnings)
        self.assertEqual(version.planner, proposal.planner)
        self.assertEqual(version.planner_version, proposal.planner_version)
        self.assertEqual(PlanStore(self.project).get_proposal(goal.goal_id, proposal.plan_id).to_dict(), before)
        stored = PlanStore(self.project).get_version(goal.goal_id, version.version_id)
        self.assertEqual(stored.confidence, proposal.confidence)
        self.assertEqual(stored.quality_warnings, proposal.quality_warnings)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])
        with self.assertRaisesRegex(ValueError, "already decided|already.*decided"):
            self.service.decide_plan(
                "demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator,
            )

    def test_phase_c_reject_regenerate_and_modified_approval_preserve_history(self):
        goal, proposal = self.generate()
        original = proposal.to_dict()
        decision, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "rejected", principal=self.operator,
            reason="revise scope",
        )
        self.assertIsNone(version)
        self.assertEqual(decision.status.value, "rejected")
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])
        self.planner.outputs.append(v2_plan_json(priority=75))
        regenerated = self.service.generate_plan("demo", goal.goal_id, principal=self.operator)
        _, approved = self.service.decide_plan(
            "demo", goal.goal_id, regenerated.plan_id, "modified",
            principal=self.operator, modified_output=v2_plan_json(priority=80),
        )
        details = self.service.get_plan_details("demo", goal.goal_id)
        self.assertEqual(len(details["proposals"]), 2)
        self.assertEqual(details["proposals"][0], original)
        self.assertEqual(approved.nodes[0].priority, 80)
        self.assertEqual(approved.planner, "operator")
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_phase_c_rejection_records_a_stale_proposal_without_approving_it(self):
        goal, proposal = self.generate()
        store = PlanStore(self.project)
        store.update_goal(store.get_goal(goal.goal_id).revise(description="Changed objective"))
        decision, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "rejected",
            principal=self.operator, reason="stale; regenerate",
        )
        self.assertEqual(decision.status.value, "rejected")
        self.assertIsNone(version)
        self.assertEqual(store.get_proposal(goal.goal_id, proposal.plan_id), proposal)
        self.assertEqual(store.versions(goal.goal_id)[0], [])
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_phase_c_pending_replan_is_awaiting_approval(self):
        goal, proposal = self.generate()
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator,
        )
        request = self.service.request_plan_replan(
            "demo", goal.goal_id, version.version_id, "Add another pass",
            principal=self.operator,
        )
        self.planner.outputs.append(v2_plan_json(priority=70))
        pending = self.service.generate_replan(
            "demo", goal.goal_id, request.request_id, principal=self.operator,
        )
        details = self.service.get_plan_details("demo", goal.goal_id)
        self.assertEqual(details["latest_proposal"]["plan_id"], pending.plan_id)
        self.assertEqual(details["derived_status"], "awaiting_plan_approval")
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_phase_c_invalid_full_modified_graph_is_rejected_without_decision(self):
        goal, proposal = self.generate()
        invalid = json.loads(v2_plan_json())
        invalid["edges"] = [{"from_task_key": "skeleton", "to_task_key": "missing"}]
        with self.assertRaises(ValueError):
            self.service.decide_plan(
                "demo", goal.goal_id, proposal.plan_id, "modified",
                principal=self.operator, modified_output=json.dumps(invalid),
            )
        store = PlanStore(self.project)
        self.assertEqual(store.decisions(goal.goal_id)[0], [])
        self.assertEqual(store.versions(goal.goal_id)[0], [])
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_phase_c_graph_links_appear_only_after_explicit_activation(self):
        goal, proposal = self.generate()
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator,
        )
        approved = self.service.get_plan_details("demo", goal.goal_id)
        self.assertIsNone(approved["graph"]["nodes"][0]["linked_task_id"])
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])
        self.service.activate_plan("demo", goal.goal_id, version.version_id, principal=self.operator)
        active = self.service.get_plan_details("demo", goal.goal_id)
        self.assertIsNotNone(active["graph"]["nodes"][0]["linked_task_id"])
        self.assertEqual(len(TaskStore(self.project).scan_tasks()[0]), 1)

    def test_phase_c_privileged_non_human_principal_cannot_decide_or_activate(self):
        goal, proposal = self.generate()
        planner = Principal(
            "service:planner", PrincipalType.SERVICE, "Planner Service",
            PrincipalSource.SYSTEM, True,
        )
        authorization = AuthorizationService(StaticAuthorizationPolicy(
            schema_version=1,
            roles={"planner": frozenset({Capability.PLAN_DECIDE, Capability.PLAN_EXECUTE})},
            grants={planner.principal_id: PrincipalGrant(planner, ("planner",), frozenset({"demo"}))},
            policy_id="phase-c-test",
        ))
        self.service.authorization = authorization
        self.service.plan_service.authorization = authorization
        with self.assertRaisesRegex(ValueError, "operator_required"):
            self.service.decide_plan(
                "demo", goal.goal_id, proposal.plan_id, "approved", principal=planner,
            )

        self.service.authorization = self.service.plan_service.authorization = AuthorizationService(
            StaticAuthorizationPolicy(
                schema_version=1,
                roles={"operator": frozenset({Capability.PLAN_DECIDE, Capability.PLAN_EXECUTE})},
                grants={self.operator.principal_id: PrincipalGrant(
                    self.operator, ("operator",), frozenset({"demo"}),
                )},
                policy_id="phase-c-operator-test",
            )
        )
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator,
        )
        self.service.authorization = authorization
        self.service.plan_service.authorization = authorization
        with self.assertRaisesRegex(ValueError, "operator_required"):
            self.service.activate_plan(
                "demo", goal.goal_id, version.version_id, principal=planner,
            )
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_phase_c_phase_b_approved_record_without_new_evidence_still_loads(self):
        goal, proposal = self.generate()
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator,
        )
        path = self.project.ai_dir / "goals" / goal.goal_id / "approved" / f"{version.version_id}.json"
        payload = json.loads(path.read_text())
        payload.pop("confidence")
        payload.pop("quality_warnings")
        path.write_text(json.dumps(payload, sort_keys=True))
        before = path.read_bytes()
        loaded = PlanStore(self.project).get_version(goal.goal_id, version.version_id)
        self.assertIsNone(loaded.confidence)
        self.assertEqual(loaded.quality_warnings, ())
        self.assertEqual(loaded.to_dict(), payload)
        self.assertEqual(path.read_bytes(), before)

    def test_phase_c_web_renders_schema_v2_review_and_separate_activation(self):
        goal, proposal = self.generate()
        details = self.service.get_plan_details("demo", goal.goal_id)
        permissions = {"plan.read", "plan.generate", "plan.decide", "plan.execute"}
        page = _goal_rows(details, permissions, self.service.planner_names())
        self.assertIn("Foundation", page)
        self.assertIn("single_task_plan", page)
        self.assertIn("validation: unit", page)
        self.assertIn("Modify &amp; Approve", page)
        self.assertNotIn("Activate", page)
        self.assertNotIn("Publish", page)
        proposal_visual = _plan_evolution_page(details)
        self.assertIn("Generated proposal", proposal_visual)
        self.assertIn("awaiting human approval", proposal_visual)

        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator,
        )
        approved_page = _goal_rows(
            self.service.get_plan_details("demo", goal.goal_id), permissions,
            self.service.planner_names(),
        )
        self.assertIn("Activate", approved_page)
        self.assertNotIn("linked task", approved_page.lower())
        self.service.activate_plan("demo", goal.goal_id, version.version_id, principal=self.operator)
        active_details = self.service.get_plan_details("demo", goal.goal_id)
        active_page = _goal_rows(active_details, permissions, self.service.planner_names())
        self.assertIn("/tasks/", active_page)
        visual = _plan_evolution_page(active_details, selected_version_id=version.version_id)
        self.assertIn("Project status", visual)
        self.assertIn("Validation expectations", visual)
        self.assertNotIn("Auto-publish", visual)

        settings = Settings(
            repository_root=self.root, projects_root=self.projects,
            agent_config=self.root / "agents.json", plugin_root=self.root / "plugins",
            telegram_token="token", allowed_user_id=123,
        )
        paths = {route.path for route in create_app(settings=settings, service=self.service).routes}
        self.assertIn("/goals/{project}/{goal_id}/graph", paths)

    def test_phase_c_web_returns_safe_conflict_for_stale_approval(self):
        goal, proposal = self.generate()
        store = PlanStore(self.project)
        store.update_goal(store.get_goal(goal.goal_id).revise(description="Changed objective"))
        settings = Settings(
            repository_root=self.root, projects_root=self.projects,
            agent_config=self.root / "agents.json", plugin_root=self.root / "plugins",
            telegram_token="token", allowed_user_id=123,
        )
        app = create_app(settings=settings, service=self.service)
        endpoint = next(
            route.endpoint for route in app.routes
            if route.path == "/goals/{project}/{goal_id}/plans/{plan_id}/{decision}"
            and "POST" in route.methods
        )
        with self.assertRaises(HTTPException) as caught:
            endpoint("demo", goal.goal_id, proposal.plan_id, "approved")
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("objective", str(caught.exception.detail).lower())
        self.assertNotIn("Changed objective", str(caught.exception.detail))
        self.assertEqual(store.versions(goal.goal_id)[0], [])
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])


if __name__ == "__main__":
    unittest.main()
