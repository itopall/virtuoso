import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fakes import FakeAdapter
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.authorization import Principal
from virtuoso.core.planning import (
    AdvisoryPlanner,
    PlanProposalStatus,
    PlannerExecutionError,
    PlannerResultError,
    epic_id_for,
    node_id_for,
    parse_plan_output,
)
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.validation import ValidationCheck, ValidationPipeline, ValidationProfile
from virtuoso.planners.cli import ConfiguredCliAdvisoryPlanner
from virtuoso.planners.registry import PlannerDefinition, PlannerRegistry
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore


def representative_plan():
    epics = [
        ("foundation", "Foundation"),
        ("authentication", "Authentication"),
        ("products", "Products"),
        ("inventory", "Inventory"),
        ("tests", "Tests"),
    ]
    tasks = [
        ("backend-skeleton", "foundation", "Create backend skeleton", "Create the minimal REST application structure.", "code.generate"),
        ("user-model", "authentication", "Create user model", "Add the persistent user representation.", "code.modify"),
        ("authentication-api", "authentication", "Create authentication API", "Implement authentication service and HTTP endpoints.", "code.modify"),
        ("product-model", "products", "Create product model", "Add the persistent product representation.", "code.modify"),
        ("product-crud", "products", "Create product CRUD", "Implement product create, read, update, and delete endpoints.", "code.modify"),
        ("inventory-model", "inventory", "Create inventory model", "Add inventory storage and stock service behavior.", "code.modify"),
        ("inventory-api", "inventory", "Create inventory API", "Expose inventory operations through REST endpoints.", "code.modify"),
        ("integration-tests", "tests", "Add integration tests", "Test authentication, product, and inventory workflows.", "test.write"),
    ]
    edges = [
        ("backend-skeleton", "user-model"),
        ("user-model", "authentication-api"),
        ("backend-skeleton", "product-model"),
        ("product-model", "product-crud"),
        ("backend-skeleton", "inventory-model"),
        ("inventory-model", "inventory-api"),
        ("authentication-api", "integration-tests"),
        ("product-crud", "integration-tests"),
        ("inventory-api", "integration-tests"),
    ]
    return {
        "schema_version": 2,
        "summary": "A dependency-aware REST backend implementation plan.",
        "confidence": 0.91,
        "epics": [
            {
                "epic_key": key,
                "title": title,
                "description": f"{title} project work.",
                "display_order": index * 10,
                "metadata": {},
            }
            for index, (key, title) in enumerate(epics, 1)
        ],
        "nodes": [
            {
                "node_key": key,
                "epic_key": epic,
                "title": title,
                "description": description,
                "execution_kind": "task",
                "required_capabilities": [capability],
                "preferred_capabilities": [],
                "requested_agent": "auto",
                "validation_expectations": ["unit"],
                "priority": 50,
                "metadata": {},
            }
            for key, epic, title, description, capability in tasks
        ],
        "edges": [{"from": source, "to": target} for source, target in edges],
    }


def legacy_plan():
    return {
        "schema_version": 1,
        "summary": "Legacy compatible plan.",
        "confidence": 0.8,
        "nodes": [{
            "node_key": "legacy-task",
            "title": "Legacy task",
            "description": "Execute the legacy task safely.",
            "required_capabilities": ["code.modify"],
            "preferred_capabilities": [],
            "requested_agent": "auto",
        }],
        "edges": [],
    }


class OutputPlanner(AdvisoryPlanner):
    name = "fake"
    version = "1"

    def __init__(self):
        self.outputs = []

    def plan(self, context):
        value = self.outputs.pop(0)
        if isinstance(value, Exception):
            raise value
        return parse_plan_output(json.dumps(value), context, planner=self.name, planner_version=self.version,
                                 max_nodes=context.max_nodes, max_edges=context.max_edges)


class PlannerSchemaV2GenerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        agent = AgentDefinition(
            "worker", "tests.fakes:FakeAdapter", "Worker", True, "fake", 5,
            capabilities=(
                AgentTaskCapability.CODE_GENERATE,
                AgentTaskCapability.CODE_MODIFY,
                AgentTaskCapability.TEST_WRITE,
            ),
        )
        agents = AgentRegistry([agent], default_agent="worker")
        agents.register_instance(agent, FakeAdapter("worker", []))
        self.definition = PlannerDefinition(
            "fake", "virtuoso.planners.cli:ConfiguredCliAdvisoryPlanner", True,
            "fake", ("{prompt}",), 2, "1", max_nodes=12, max_edges=30,
        )
        self.planner = OutputPlanner()
        planners = PlannerRegistry([self.definition], default_planner="fake")
        planners.register_instance(self.definition, self.planner)
        profile = ValidationProfile(
            "default",
            [ValidationCheck("unit", [sys.executable, "-c", "pass"], 5, True, "task_workspace", {})],
        )
        self.service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=agents,
            planner_registry=planners,
            validation_pipeline=ValidationPipeline(profile, object()),
            event_outbox_retry_seconds=0,
        )
        self.operator = Principal.local_operator()
        self.goal = self.service.create_goal(
            "demo", "REST backend", "Create a small REST backend with authentication, products and inventory.",
            principal=self.operator,
        )

    def tearDown(self):
        self.temp.cleanup()

    def context(self):
        return self.service.plan_service._context(self.project, self.goal, self.definition)

    def parse(self, payload, **limits):
        return parse_plan_output(
            json.dumps(payload) if not isinstance(payload, str) else payload,
            self.context(), planner="fake", planner_version="1",
            max_nodes=limits.get("max_nodes", 12), max_edges=limits.get("max_edges", 30),
            max_plan_bytes=limits.get("max_plan_bytes", 256 * 1024),
        )

    def generate(self, payload):
        self.planner.outputs.append(payload)
        return self.service.generate_plan("demo", self.goal.goal_id, principal=self.operator)

    def test_context_is_bounded_structured_and_deterministically_serialized(self):
        context = self.context()
        self.assertEqual(context.schema_version, 2)
        self.assertEqual(context.source_request, self.goal.source_request)
        self.assertEqual(context.objective_revision, 1)
        self.assertEqual(context.max_nodes, 12)
        self.assertEqual(context.max_edges, 30)
        self.assertEqual(context.known_capabilities, ("code.generate", "code.modify", "test.write"))
        self.assertEqual(context.known_agents, ("worker",))
        self.assertEqual(context.known_validation_expectations, ("default", "unit"))
        self.assertTrue(context.planning_policy_constraints["require_plan_approval"])
        self.assertFalse(context.planning_policy_constraints["automatic_publish"])
        self.assertEqual(context.serialize(), context.serialize())
        self.assertEqual(json.loads(context.serialize()), context.to_dict())

    def test_schema_v2_capability_context_respects_routing_policy_narrowing(self):
        (self.project.project_ai_dir / "routing.json").write_text(json.dumps({
            "schema_version": 1,
            "required_capabilities": [],
            "preferred_capabilities": [],
            "preferred_agents": [],
            "excluded_agents": ["worker"],
        }))
        context = self.context()
        self.assertEqual(context.known_agents, ())
        self.assertEqual(context.known_capabilities, ())
        with self.assertRaisesRegex(PlannerResultError, "not available"):
            self.parse(representative_plan())
        legacy = self.parse(legacy_plan())
        self.assertEqual(legacy.schema_version, 1)

    def test_representative_multi_epic_plan_generates_inert_round_trip(self):
        proposal = self.generate(representative_plan())
        self.assertEqual(proposal.status, PlanProposalStatus.GENERATED)
        self.assertEqual(len(proposal.epics), 5)
        self.assertEqual(len(proposal.nodes), 8)
        self.assertEqual(len(proposal.edges), 9)
        stored = PlanStore(self.project).get_proposal(self.goal.goal_id, proposal.plan_id)
        self.assertEqual(stored.to_dict(), proposal.to_dict())
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])
        self.assertEqual(PlanStore(self.project).versions(self.goal.goal_id)[0], [])

    def test_epic_node_and_edge_keys_resolve_to_authoritative_ids(self):
        proposal = self.parse(representative_plan())
        epics = {item.epic_key: item for item in proposal.epics}
        nodes = {item.node_key: item for item in proposal.nodes}
        for key, epic in epics.items():
            self.assertEqual(epic.epic_id, epic_id_for(proposal.plan_id, key))
        for key, node in nodes.items():
            self.assertEqual(node.node_id, node_id_for(proposal.plan_id, key))
        self.assertIn(
            (nodes["backend-skeleton"].node_id, nodes["user-model"].node_id),
            {(item.from_node, item.to_node) for item in proposal.edges},
        )
        self.assertEqual(nodes["user-model"].epic_id, epics["authentication"].epic_id)

    def test_planner_internal_ids_and_derivation_collisions_are_rejected(self):
        cases = []
        with_id = representative_plan(); with_id["epics"][0]["epic_id"] = "epic_planner"
        cases.append(with_id)
        with_id = representative_plan(); with_id["nodes"][0]["node_id"] = "node_planner"
        cases.append(with_id)
        with_id = representative_plan(); with_id["edges"][0]["edge_id"] = "edge_planner"
        cases.append(with_id)
        for payload in cases:
            with self.subTest(fields=payload):
                with self.assertRaisesRegex(PlannerResultError, "fields"):
                    self.parse(payload)
        with patch("virtuoso.core.planning.node_id_for", return_value="node_collision"):
            with self.assertRaisesRegex(PlannerResultError, "collision"):
                self.parse(representative_plan())

    def test_unknown_epic_and_task_dependency_keys_are_rejected(self):
        payload = representative_plan(); payload["nodes"][0]["epic_key"] = "missing"
        with self.assertRaisesRegex(PlannerResultError, "unknown epic"):
            self.parse(payload)
        payload = representative_plan(); payload["edges"][0]["to"] = "missing"
        with self.assertRaisesRegex(PlannerResultError, "unknown node"):
            self.parse(payload)

    def test_unknown_capability_and_validation_expectation_are_rejected(self):
        payload = representative_plan(); payload["nodes"][0]["required_capabilities"] = ["unknown.capability"]
        with self.assertRaisesRegex(PlannerResultError, "capability"):
            self.parse(payload)
        payload = representative_plan(); payload["nodes"][0]["validation_expectations"] = ["pytest tests"]
        with self.assertRaisesRegex(PlannerResultError, "expectation"):
            self.parse(payload)

    def test_malformed_unexpected_schema_and_oversized_output_are_rejected(self):
        with self.assertRaisesRegex(PlannerResultError, "valid JSON"):
            self.parse("not-json")
        payload = representative_plan(); payload["schema_version"] = 3
        with self.assertRaisesRegex(PlannerResultError, "fields"):
            self.parse(payload)
        with self.assertRaisesRegex(PlannerResultError, "exceeds"):
            self.parse(json.dumps(representative_plan()) + (" " * 2048), max_plan_bytes=1024)

    def test_cycle_is_rejected_by_central_dag_validation(self):
        payload = representative_plan()
        payload["edges"].append({"from": "integration-tests", "to": "backend-skeleton"})
        with self.assertRaisesRegex(PlannerResultError, "acyclic"):
            self.parse(payload)

    def test_quality_warnings_are_deterministic_and_do_not_rewrite_plan(self):
        payload = representative_plan()
        payload["epics"].append({
            "epic_key": "empty", "title": "Empty", "description": "No tasks yet.",
            "display_order": 60, "metadata": {},
        })
        proposal = self.parse(payload)
        self.assertIn("isolated_epic:empty", proposal.quality_warnings)
        self.assertEqual(proposal.quality_warnings, tuple(sorted(proposal.quality_warnings)))
        self.assertEqual(len(proposal.nodes), 8)

        one = representative_plan()
        one["nodes"] = one["nodes"][:1]; one["epics"] = one["epics"][:1]; one["edges"] = []
        warning = self.parse(one)
        self.assertIn("single_task_plan", warning.quality_warnings)
        self.assertEqual(warning.nodes[0].node_key, "backend-skeleton")

    def test_prompt_encodes_schema_limits_gates_and_quality_rules(self):
        prompt = ConfiguredCliAdvisoryPlanner(self.definition).build_prompt(self.context())
        normalized = prompt.lower()
        required = (
            "json only", "maximum 12 tasks", "completion-only", "no cycles",
            "no autonomous publishing", "deployment tasks", "actual prerequisite",
            "avoid unnecessary sequential", "independently reviewable", "requested_agent=auto",
            "exactly one epic", "human approval", "task-level human review",
        )
        for phrase in required:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, normalized)
        self.assertNotIn("Antigravity", prompt)
        self.assertNotIn("Claude", prompt)
        self.assertNotIn("Codex", prompt)

    def test_planner_failure_is_durable_bounded_and_creates_no_executable_state(self):
        for error in (PlannerExecutionError("timeout"), PlannerExecutionError("planner_nonzero_exit")):
            with self.subTest(error=str(error)):
                self.planner.outputs.append(error)
                proposal = self.service.generate_plan("demo", self.goal.goal_id, principal=self.operator)
                self.assertEqual(proposal.status, PlanProposalStatus.FAILED)
                self.assertLessEqual(len(proposal.failure_reason), 500)
                self.assertIn(str(error), proposal.failure_reason)
        store = PlanStore(self.project)
        self.assertEqual(store.versions(self.goal.goal_id)[0], [])
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_schema_v1_output_remains_intentionally_supported(self):
        proposal = self.generate(legacy_plan())
        self.assertEqual(proposal.status, PlanProposalStatus.GENERATED)
        self.assertEqual(proposal.schema_version, 1)
        self.assertEqual(proposal.epics, ())
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_schema_v2_replan_preserves_existing_node_identity_deterministically(self):
        proposal = self.generate(representative_plan())
        _, version = self.service.decide_plan(
            "demo", self.goal.goal_id, proposal.plan_id, "approved", principal=self.operator,
        )
        request = self.service.request_plan_replan(
            "demo", self.goal.goal_id, version.version_id, "Refine the approved plan",
            principal=self.operator,
        )
        self.planner.outputs.append(representative_plan())
        replan = self.service.generate_replan(
            "demo", self.goal.goal_id, request.request_id, principal=self.operator,
        )
        self.assertEqual(replan.status, PlanProposalStatus.GENERATED)
        original = {item.node_key: item.node_id for item in version.nodes}
        regenerated = {item.node_key: item.node_id for item in replan.nodes}
        self.assertEqual(regenerated, original)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])


if __name__ == "__main__":
    unittest.main()
