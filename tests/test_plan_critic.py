import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fakes import FakeAdapter, installed_agy
from virtuoso.agents.antigravity import AntigravityAdapter
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.authorization import Principal
from virtuoso.core.models import ExecutionResult, WorkspaceAccessPolicy
from virtuoso.core.plan_critic import (
    PlanCritic,
    PlanCriticError,
    PlanCriticResult,
    PlanCriticStatus,
    parse_plan_critic_output,
)
from virtuoso.core.planning import AdvisoryPlanner, parse_plan_output
from virtuoso.core.project_policy import (
    ProjectPolicy,
    _canonical,
    build_policy,
)
from virtuoso.core.task_service import CoordinationService
from virtuoso.critics.antigravity import (
    ANTIGRAVITY_CRITIC_ENVIRONMENT_ALLOWLIST,
    AntigravityCriticEmptyOutputError,
    AntigravityCriticEnvelopeError,
    AntigravityCriticStructuredOutputError,
    AntigravityCriticTimeoutError,
    AntigravityPlanCritic,
)
from virtuoso.critics.registry import CriticConfigError, CriticDefinition, CriticRegistry
from virtuoso.planners.registry import PlannerDefinition, PlannerRegistry
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore


def plan_json(task_key="backend-skeleton"):
    return json.dumps({
        "schema_version": 2,
        "summary": "REST backend plan",
        "confidence": 0.9,
        "epics": [{
            "epic_key": "foundation", "title": "Foundation",
            "description": "Shared backend foundation", "display_order": 1,
            "metadata": {},
        }],
        "nodes": [{
            "node_key": task_key, "epic_key": "foundation",
            "title": "Backend skeleton", "description": "Build the service skeleton",
            "execution_kind": "task", "required_capabilities": ["code.modify"],
            "preferred_capabilities": [], "requested_agent": "auto",
            "validation_expectations": [], "priority": 80, "metadata": {},
        }],
        "edges": [],
    })


def critic_payload(**changes):
    payload = {
        "schema_version": 1,
        "summary": "The foundation is viable but persistence coverage is missing.",
        "overall_risk": "warning",
        "findings": [{
            "severity": "warning", "category": "validation",
            "title": "Persistence migration omitted",
            "description": "The plan has no explicit migration validation.",
            "affected_epic_keys": ["foundation"],
            "affected_task_keys": ["backend-skeleton"],
            "recommendation": "Add migration validation during human plan revision.",
        }],
    }
    payload.update(changes)
    return payload


def critic_json(**changes):
    return json.dumps(critic_payload(**changes))


def antigravity_envelope(structured_output=None, **changes):
    payload = {
        "conversation_id": "00000000-0000-4000-8000-000000000001",
        "status": "SUCCESS",
        "response": critic_json(),
        "duration_seconds": 0.5,
        "num_turns": 1,
        "structured_output": (
            critic_payload() if structured_output is None else structured_output
        ),
        "json_schema": {},
        "usage": {
            "input_tokens": 100,
            "output_tokens": 50,
            "thinking_tokens": 10,
            "cache_read_tokens": 0,
            "total_tokens": 150,
        },
    }
    payload.update(changes)
    return json.dumps(payload)


class OutputPlanner(AdvisoryPlanner):
    name = "fake"
    version = "1"

    def __init__(self):
        self.outputs = []

    def plan(self, context):
        return parse_plan_output(
            self.outputs.pop(0), context, planner=self.name,
            planner_version=self.version,
        )


class FakeCritic(PlanCritic):
    def __init__(self, definition, outputs=None):
        self.definition = definition
        self.outputs = list(outputs or [])
        self.contexts = []

    def review(self, context):
        self.contexts.append(context)
        value = self.outputs.pop(0)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, PlanCriticResult):
            return value
        return parse_plan_critic_output(
            value, context, provider_identity=self.definition.name,
            provider_version=self.definition.version,
            max_findings=self.definition.max_findings,
            max_summary_chars=self.definition.max_summary_chars,
            max_finding_chars=self.definition.max_finding_chars,
            max_output_bytes=self.definition.max_output_bytes,
        )


class ContractRunner:
    def __init__(
        self, output=None, *, failure=None, version="1.5.25",
        omit_help_token=None,
    ):
        self.output = output
        self.failure = failure
        self.version = version
        self.omit_help_token = omit_help_token
        self.calls = []
        self.delivered_prompts = []

    def run(self, argv, **kwargs):
        arguments = list(argv)
        self.calls.append((arguments, kwargs))
        if arguments[1:] == ["--version"]:
            return ExecutionResult(True, "critic", 0, stdout=self.version)
        if arguments[1:] == ["--help"]:
            output = (
                "--mode accept-edits plan --print --sandbox "
                "--output-format text json stream-json --json-schema"
            )
            if self.omit_help_token:
                output = output.replace(self.omit_help_token, "")
            return ExecutionResult(
                True, "critic", 0, stdout=output,
            )
        if arguments[-1] == "--version":
            return ExecutionResult(True, "critic", 0, stdout=self.version)
        if self.failure:
            return ExecutionResult(False, "critic", None, error_type=self.failure)
        prompt_index = arguments.index("--print") + 1
        self.delivered_prompts.append(arguments[prompt_index])
        output = self.output
        if output is None:
            envelope = json.loads(antigravity_envelope())
        elif isinstance(output, str):
            try:
                envelope = json.loads(output)
            except json.JSONDecodeError:
                envelope = None
        else:
            envelope = None
        if isinstance(envelope, dict) and envelope.get("json_schema") == {}:
            envelope["json_schema"] = json.loads(
                arguments[arguments.index("--json-schema") + 1]
            )
            output = json.dumps(envelope)
        return ExecutionResult(True, "critic", 0, stdout=output)


class PlanCriticTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        agent = AgentDefinition(
            "worker", "tests.fakes:FakeAdapter", "Worker", True, "fake", 5,
            capabilities=(AgentTaskCapability.CODE_MODIFY,),
        )
        agents = AgentRegistry([agent], default_agent="worker")
        agents.register_instance(agent, FakeAdapter("worker", []))
        planner_definition = PlannerDefinition(
            "fake", "virtuoso.planners.cli:ConfiguredCliAdvisoryPlanner", True,
            "fake", ("{prompt}",), 2, "1",
        )
        self.planner = OutputPlanner()
        planners = PlannerRegistry([planner_definition], default_planner="fake")
        planners.register_instance(planner_definition, self.planner)
        self.critic_definition = CriticDefinition(
            "fake-critic", "tests.test_plan_critic:FakeCritic", True, "fake",
            2, "1", ("plan.review", "dependency.analyze", "risk.analyze"),
        )
        self.critic = FakeCritic(self.critic_definition)
        critics = CriticRegistry([self.critic_definition])
        critics.register_instance(self.critic_definition, self.critic)
        self.service = CoordinationService(
            repository_root=self.root, projects_root=self.projects,
            agent_registry=agents, planner_registry=planners,
            critic_registry=critics, event_outbox_retry_seconds=0,
        )
        self.operator = Principal.local_operator()

    def tearDown(self):
        self.temp.cleanup()

    def generate(self, task_key="backend-skeleton"):
        goal = self.service.create_goal(
            "demo", "Warehouse API", "Build a safe REST backend",
            principal=self.operator,
        )
        self.planner.outputs.append(plan_json(task_key))
        proposal = self.service.generate_plan(
            "demo", goal.goal_id, principal=self.operator,
        )
        context = self.service.plan_service.critic_context(
            "demo", goal.goal_id, proposal.plan_id,
        )
        return goal, proposal, context

    def test_source_configuration_is_disabled_and_fail_closed_by_default(self):
        path = Path(__file__).resolve().parents[1] / "config" / "critics.json"
        registry = CriticRegistry.from_file(path)
        self.assertIsNone(registry.default_critic)
        self.assertEqual(registry.keys(), ())
        with self.assertRaises(CriticConfigError):
            registry.definition("antigravity-plan-critic")

    def test_pre_critic_project_policy_record_remains_readable(self):
        policy = build_policy(
            "demo", 1, "standard", {}, created_by="operator:local",
            supersedes_policy_id=None,
        )
        raw = policy.to_dict()
        raw["rules"]["planning"].pop("require_plan_critic", None)
        raw["fingerprint"] = _canonical({
            "schema_version": 1, "project": raw["project"],
            "version": raw["version"], "profile": raw["profile"],
            "rules": raw["rules"],
        })
        loaded = ProjectPolicy.from_dict(raw)
        self.assertFalse(loaded.rules.planning.require_plan_critic)

    def test_valid_json_parses_to_immutable_fingerprinted_result(self):
        _, _, context = self.generate()
        result = parse_plan_critic_output(
            critic_json(), context, provider_identity="fake-critic",
            provider_version="1",
        )
        self.assertEqual(result.status, PlanCriticStatus.SUCCEEDED)
        self.assertEqual(result.input_fingerprint, context.input_fingerprint)
        self.assertEqual(result.findings[0].affected_task_keys, ("backend-skeleton",))
        with self.assertRaises(Exception):
            result.findings[0].affected_task_keys += ("other",)

    def test_unknown_task_and_epic_references_are_rejected(self):
        _, _, context = self.generate()
        base = json.loads(critic_json())
        for field, value in (("affected_task_keys", ["unknown"]), ("affected_epic_keys", ["unknown"])):
            with self.subTest(field=field):
                changed = json.loads(json.dumps(base)); changed["findings"][0][field] = value
                with self.assertRaises(PlanCriticError):
                    parse_plan_critic_output(json.dumps(changed), context, provider_identity="fake", provider_version="1")

    def test_invalid_category_severity_malformed_and_executable_fields_rejected(self):
        _, _, context = self.generate()
        for value in ("{", json.dumps({**json.loads(critic_json()), "command": "rm -rf ."})):
            with self.assertRaises(PlanCriticError):
                parse_plan_critic_output(value, context, provider_identity="fake", provider_version="1")
        for field, value in (("severity", "critical"), ("category", "shell")):
            payload = json.loads(critic_json()); payload["findings"][0][field] = value
            with self.assertRaises(PlanCriticError):
                parse_plan_critic_output(json.dumps(payload), context, provider_identity="fake", provider_version="1")
        payload = json.loads(critic_json())
        payload["findings"][0]["recommendation"] = "rm -rf ./workspace"
        with self.assertRaisesRegex(PlanCriticError, "executable"):
            parse_plan_critic_output(
                json.dumps(payload), context, provider_identity="fake",
                provider_version="1",
            )

    def test_invalid_encoding_excessive_findings_and_provider_ids_are_rejected(self):
        _, _, context = self.generate()
        with self.assertRaisesRegex(PlanCriticError, "encoding"):
            parse_plan_critic_output(
                b"\xff", context, provider_identity="fake", provider_version="1",
            )
        payload = json.loads(critic_json())
        payload["findings"] = payload["findings"] * 2
        with self.assertRaisesRegex(PlanCriticError, "limit"):
            parse_plan_critic_output(
                json.dumps(payload), context, provider_identity="fake",
                provider_version="1", max_findings=1,
            )
        payload = json.loads(critic_json())
        payload["findings"][0]["finding_id"] = "provider-controlled"
        with self.assertRaisesRegex(PlanCriticError, "schema"):
            parse_plan_critic_output(
                json.dumps(payload), context, provider_identity="fake",
                provider_version="1",
            )
        duplicate_key_json = critic_json().replace(
            '"schema_version": 1',
            '"schema_version": 1, "schema_version": 1',
        )
        with self.assertRaisesRegex(PlanCriticError, "duplicate"):
            parse_plan_critic_output(
                duplicate_key_json, context, provider_identity="fake",
                provider_version="1",
            )

    def test_constructed_provider_result_cannot_bypass_reference_validation(self):
        goal, proposal, context = self.generate()
        valid = parse_plan_critic_output(
            critic_json(), context, provider_identity="fake-critic",
            provider_version="1",
        )
        finding = replace(
            valid.findings[0], affected_task_keys=("unknown-task",),
        )
        self.critic.outputs.append(replace(valid, findings=(finding,)))
        result = self.service.review_plan(
            "demo", goal.goal_id, proposal.plan_id,
            principal=self.operator, critic_name="fake-critic",
        )
        self.assertEqual(result.status, PlanCriticStatus.FAILED)
        self.assertIn("task_reference_unknown", result.failure_reason)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_stored_records_reject_invalid_finding_collection_types(self):
        _, _, context = self.generate()
        result = parse_plan_critic_output(
            critic_json(), context, provider_identity="fake-critic",
            provider_version="1",
        ).to_dict()
        result["findings"][0]["affected_task_keys"] = "backend-skeleton"
        with self.assertRaises(PlanCriticError):
            PlanCriticResult.from_dict(result)

    def test_storage_rejects_evidence_for_an_unknown_proposal(self):
        _, _, context = self.generate()
        result = parse_plan_critic_output(
            critic_json(), context, provider_identity="fake-critic",
            provider_version="1",
        )
        with self.assertRaises(OSError):
            PlanStore(self.project).create_critic_result(
                replace(
                    result, plan_id="plan_00000000000000000000000000000000",
                    proposal_id="plan_00000000000000000000000000000000",
                )
            )

    def test_oversized_output_is_rejected(self):
        _, _, context = self.generate()
        with self.assertRaisesRegex(PlanCriticError, "size"):
            parse_plan_critic_output(critic_json() + (" " * 4096), context, provider_identity="fake", provider_version="1", max_output_bytes=1024)

    def test_result_is_durable_and_regeneration_makes_old_evidence_stale(self):
        from virtuoso.gateways.web import _plan_evolution_page
        goal, proposal, context = self.generate()
        self.critic.outputs.append(critic_json())
        result = self.service.review_plan(
            "demo", goal.goal_id, proposal.plan_id,
            principal=self.operator, critic_name="fake-critic",
        )
        stored = PlanStore(self.project).get_critic_result(goal.goal_id, result.critic_id)
        self.assertEqual(stored, result)
        self.assertEqual(stored.input_fingerprint, context.input_fingerprint)
        self.planner.outputs.append(plan_json("replacement"))
        newer = self.service.generate_plan("demo", goal.goal_id, principal=self.operator)
        details = self.service.get_plan_details("demo", goal.goal_id, principal=self.operator)
        old = next(item for item in details["critic_results"] if item["critic_id"] == result.critic_id)
        self.assertTrue(old["stale"])
        self.assertEqual(details["latest_proposal"]["plan_id"], newer.plan_id)
        page = _plan_evolution_page(details)
        self.assertIn("Historical critic evidence", page)
        self.assertIn("Persistence migration omitted", page)

    def test_policy_context_change_makes_evidence_stale(self):
        goal, proposal, _ = self.generate()
        self.critic.outputs.append(critic_json())
        result = self.service.review_plan(
            "demo", goal.goal_id, proposal.plan_id,
            principal=self.operator, critic_name="fake-critic",
        )
        original = self.service.policy_service.resolve
        self.service.policy_service.resolve = lambda project: replace(
            original(project), rules=replace(
                original(project).rules,
                planning=replace(
                    original(project).rules.planning,
                    allow_parallel_nodes=False,
                ),
            ),
        )
        details = self.service.get_plan_details(
            "demo", goal.goal_id, principal=self.operator,
        )
        evidence = next(
            item for item in details["critic_results"]
            if item["critic_id"] == result.critic_id
        )
        self.assertTrue(evidence["stale"])
        self.assertEqual(details["critic_status"], "stale")

    def test_critic_context_is_bounded_redacted_and_explicit(self):
        goal = self.service.create_goal(
            "demo", "Warehouse API",
            "Build a REST backend token=super-secret-value",
            principal=self.operator,
        )
        self.planner.outputs.append(plan_json())
        proposal = self.service.generate_plan(
            "demo", goal.goal_id, principal=self.operator,
        )
        context = self.service.plan_service.critic_context(
            "demo", goal.goal_id, proposal.plan_id,
        )
        payload = json.loads(context.serialized_input)
        self.assertNotIn("super-secret-value", context.serialized_input)
        self.assertIn("[REDACTED]", context.serialized_input)
        self.assertIn("available_capabilities", payload)
        self.assertIn("validation_expectations", payload)
        self.assertIn("dependency_edges", payload)
        self.assertNotIn("dependency_dag", payload)
        self.assertLessEqual(len(context.serialized_input.encode("utf-8")), 2 * 1024 * 1024)

    def test_modified_approval_marks_original_critic_evidence_stale(self):
        goal, proposal, _ = self.generate()
        self.critic.outputs.append(critic_json())
        result = self.service.review_plan(
            "demo", goal.goal_id, proposal.plan_id,
            principal=self.operator, critic_name="fake-critic",
        )
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "modified",
            principal=self.operator, modified_output=plan_json("replacement"),
        )
        details = self.service.get_plan_details(
            "demo", goal.goal_id, principal=self.operator,
        )
        selected = next(
            item for item in details["versions"]
            if item["version_id"] == version.version_id
        )
        evidence = next(
            item for item in selected["critic_results"]
            if item["critic_id"] == result.critic_id
        )
        self.assertTrue(evidence["stale"])
        self.assertEqual(selected["critic"]["status"], "stale")
        self.assertEqual(details["critic_status"], "stale")

    def test_optional_failure_preserves_plan_creates_no_tasks_and_allows_approval(self):
        goal, proposal, _ = self.generate()
        self.critic.outputs.append(PlanCriticError("timeout"))
        result = self.service.review_plan(
            "demo", goal.goal_id, proposal.plan_id,
            principal=self.operator, critic_name="fake-critic",
        )
        self.assertEqual(result.status, PlanCriticStatus.FAILED)
        self.assertEqual(PlanStore(self.project).get_proposal(goal.goal_id, proposal.plan_id), proposal)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved",
            principal=self.operator,
        )
        self.assertIsNotNone(version)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_enabled_default_critic_runs_after_proposal_persistence(self):
        self.service.critic_registry.default_critic = "fake-critic"
        self.critic.outputs.append(critic_json())
        goal, proposal, _ = self.generate()
        results, issues = PlanStore(self.project).critic_results(goal.goal_id)
        self.assertEqual(issues, [])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].plan_id, proposal.plan_id)
        self.assertEqual(results[0].status, PlanCriticStatus.SUCCEEDED)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_enabled_default_critic_failure_is_preserved_as_bounded_evidence(self):
        self.service.critic_registry.default_critic = "fake-critic"
        self.critic.outputs.append(PlanCriticError("x" * 1000))
        goal, proposal, _ = self.generate()
        results, issues = PlanStore(self.project).critic_results(goal.goal_id)
        self.assertEqual(issues, [])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].plan_id, proposal.plan_id)
        self.assertEqual(results[0].status, PlanCriticStatus.FAILED)
        self.assertLessEqual(len(results[0].failure_reason), 500)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_unexpected_provider_exception_cannot_break_generated_proposal(self):
        self.service.critic_registry.default_critic = "fake-critic"
        self.critic.outputs.append(RuntimeError("provider crashed"))
        goal, proposal, _ = self.generate()
        self.assertEqual(proposal.status.value, "generated")
        results, issues = PlanStore(self.project).critic_results(goal.goal_id)
        self.assertEqual(issues, [])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, PlanCriticStatus.FAILED)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

    def test_required_policy_blocks_missing_or_failed_and_accepts_current_success(self):
        original = self.service.policy_service.resolve
        self.service.policy_service.resolve = lambda project: replace(
            original(project), rules=replace(
                original(project).rules,
                planning=replace(original(project).rules.planning, require_plan_critic=True),
            ),
        )
        goal, proposal, _ = self.generate()
        with self.assertRaisesRegex(ValueError, "critic"):
            self.service.decide_plan("demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator)
        self.critic.outputs.append(PlanCriticError("process_failure"))
        self.service.review_plan(
            "demo", goal.goal_id, proposal.plan_id,
            principal=self.operator, critic_name="fake-critic",
        )
        with self.assertRaisesRegex(ValueError, "critic"):
            self.service.decide_plan("demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator)
        self.critic.outputs.append(critic_json())
        self.service.review_plan("demo", goal.goal_id, proposal.plan_id, principal=self.operator, critic_name="fake-critic")
        _, version = self.service.decide_plan("demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator)
        self.assertIsNotNone(version)

    def test_projection_and_ui_show_advisory_findings_without_actions(self):
        from virtuoso.gateways.web import _plan_evolution_page
        goal, proposal, _ = self.generate()
        self.critic.outputs.append(critic_json())
        result = self.service.review_plan(
            "demo", goal.goal_id, proposal.plan_id,
            principal=self.operator, critic_name="fake-critic",
        )
        details = self.service.get_plan_details("demo", goal.goal_id, principal=self.operator)
        self.assertEqual(details["critic"]["overall_risk"], "warning")
        self.assertFalse(details["critic"]["stale"])
        self.assertEqual(details["graph"]["critic"]["status"], "succeeded")
        page = _plan_evolution_page(details)
        self.assertIn("Plan Review / Critic Findings", page)
        self.assertIn("Persistence migration omitted", page)
        self.assertIn(result.created_at, page)
        self.assertIn(result.input_fingerprint, page)
        self.assertNotIn("Execute finding", page)

    def test_critic_run_cannot_decide_activate_or_create_tasks(self):
        goal, proposal, _ = self.generate()
        self.critic.outputs.append(critic_json())
        self.service.review_plan("demo", goal.goal_id, proposal.plan_id, principal=self.operator, critic_name="fake-critic")
        store = PlanStore(self.project)
        self.assertEqual(store.decisions(goal.goal_id)[0], [])
        self.assertEqual(store.versions(goal.goal_id)[0], [])
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])


class AntigravityPlanCriticContractTests(unittest.TestCase):
    def definition(self):
        return CriticDefinition(
            "antigravity-plan-critic", "virtuoso.critics.antigravity:AntigravityPlanCritic",
            True, "agy", 2, "1.5.25",
            ("plan.review", "dependency.analyze", "risk.analyze"),
        )

    def context(self):
        case = PlanCriticTests("test_valid_json_parses_to_immutable_fingerprinted_result")
        case.setUp(); self.addCleanup(case.tearDown)
        return case.generate()[2]

    @staticmethod
    def review(critic, context):
        with patch(
            "virtuoso.agents.antigravity.shutil.which",
            return_value="/usr/local/bin/agy",
        ):
            return critic.review(context)

    def test_read_only_argv_and_exact_cwd_contract(self):
        context = self.context(); runner = ContractRunner()
        critic = AntigravityPlanCritic(self.definition(), process_runner=runner)
        result = self.review(critic, context)
        self.assertEqual(result.status, PlanCriticStatus.SUCCEEDED)
        execution = [(argv, opts) for argv, opts in runner.calls if argv[-1] != "--version" and argv[1:] not in (["--version"], ["--help"])][-1]
        argv, options = execution
        self.assertEqual(argv[1:3], ["--output-format", "json"])
        self.assertEqual(argv[3], "--json-schema")
        schema = json.loads(argv[4])
        self.assertEqual(
            argv[5:9], ["--sandbox", "--mode", "plan", "--print"],
        )
        prompt = critic.build_prompt(context)
        self.assertEqual(argv[argv.index("--print") + 1], prompt)
        self.assertEqual(argv[-1], prompt)
        self.assertEqual(runner.delivered_prompts, [prompt])
        self.assertEqual(schema["properties"]["findings"]["maxItems"], 50)
        finding = schema["properties"]["findings"]["items"]
        self.assertEqual(
            finding["properties"]["severity"]["enum"],
            ["high", "info", "warning"],
        )
        self.assertEqual(
            finding["properties"]["affected_task_keys"]["items"]["enum"],
            ["backend-skeleton"],
        )
        self.assertEqual(
            finding["properties"]["affected_epic_keys"]["items"]["enum"],
            ["foundation"],
        )
        self.assertEqual(options["cwd"], Path(context.project_path).resolve())
        for forbidden in (
            "accept-edits", "--add-dir", "--dangerously-skip-permissions",
        ):
            self.assertNotIn(forbidden, argv)
        self.assertEqual(options["max_stdout_bytes"], self.definition().max_output_bytes)
        self.assertTrue(options["strict_output_encoding"])
        self.assertFalse(options["inherit_environment"])

        parser_probe = [
            call for call, _options in runner.calls
            if call[-1] == "--version" and len(call) > 2
        ]
        self.assertEqual(len(parser_probe), 1)
        self.assertEqual(
            parser_probe[0][1:9],
            [
                "--output-format", "json", "--json-schema", '{"type":"object"}',
                "--sandbox", "--mode", "plan", "--print",
            ],
        )
        self.assertEqual(
            parser_probe[0][parser_probe[0].index("--print") + 1],
            "critic parser contract probe",
        )

    def test_critic_environment_is_allowlisted_for_probes_and_execution(self):
        context = self.context(); runner = ContractRunner()
        critic = AntigravityPlanCritic(self.definition(), process_runner=runner)
        values = {
            "HOME": "/provider-home",
            "PATH": "/usr/local/bin:/usr/bin",
            "LANG": "C.UTF-8",
            "VIRTUOSO_SERVICE_SECRET": "must-not-leak",
            "GEMINI_API_KEY": "must-not-be-inherited",
        }
        with patch.dict(os.environ, values, clear=True):
            self.review(critic, context)
        self.assertIn("HOME", ANTIGRAVITY_CRITIC_ENVIRONMENT_ALLOWLIST)
        self.assertIn("PATH", ANTIGRAVITY_CRITIC_ENVIRONMENT_ALLOWLIST)
        self.assertEqual(
            ANTIGRAVITY_CRITIC_ENVIRONMENT_ALLOWLIST,
            {
                "HOME", "PATH", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE",
                "TMPDIR", "TMP", "TEMP", "SSL_CERT_FILE", "SSL_CERT_DIR",
            },
        )
        for _argv, options in runner.calls:
            self.assertFalse(options["inherit_environment"])
            self.assertEqual(options["environment"]["HOME"], "/provider-home")
            self.assertEqual(
                options["environment"]["PATH"], "/usr/local/bin:/usr/bin",
            )
            self.assertNotIn("VIRTUOSO_SERVICE_SECRET", options["environment"])
            self.assertNotIn("GEMINI_API_KEY", options["environment"])
            # #207: the critic's agy never starts its auto-updater either.
            self.assertEqual(options["environment"]["AGY_CLI_DISABLE_AUTO_UPDATE"], "1")

    def test_provider_envelope_status_and_shape_fail_closed(self):
        context = self.context()
        cases = {
            "error": antigravity_envelope(status="ERROR"),
            "canceled": antigravity_envelope(status="CANCELED"),
            "missing": json.dumps({
                key: value for key, value in json.loads(antigravity_envelope()).items()
                if key != "structured_output"
            }),
            "malformed": "{",
            "prose": "review looks fine",
            "unknown": antigravity_envelope(unexpected="field"),
            "invalid-utf8": b"\xff",
        }
        for name, output in cases.items():
            with self.subTest(name=name), self.assertRaises(PlanCriticError):
                self.review(
                    AntigravityPlanCritic(
                        self.definition(), process_runner=ContractRunner(output),
                    ),
                    context,
                )

    def test_provider_failures_have_explicit_error_classes(self):
        context = self.context()
        cases = (
            (
                "empty-output",
                ContractRunner(""),
                AntigravityCriticEmptyOutputError,
                "critic_provider_output_empty",
            ),
            (
                "malformed-envelope",
                ContractRunner("{"),
                AntigravityCriticEnvelopeError,
                "critic_provider_envelope_json_invalid",
            ),
            (
                "timeout",
                ContractRunner(failure="timeout"),
                AntigravityCriticTimeoutError,
                "critic_provider_timeout",
            ),
            (
                "missing-structured-output",
                ContractRunner(json.dumps({
                    key: value
                    for key, value in json.loads(antigravity_envelope()).items()
                    if key != "structured_output"
                })),
                AntigravityCriticStructuredOutputError,
                "critic_provider_structured_output_missing",
            ),
            (
                "empty-structured-output",
                ContractRunner(antigravity_envelope({})),
                AntigravityCriticStructuredOutputError,
                "critic_provider_structured_output_empty",
            ),
            (
                "invalid-structured-output-type",
                ContractRunner(antigravity_envelope([])),
                AntigravityCriticStructuredOutputError,
                "critic_provider_structured_output_invalid",
            ),
            (
                "invalid-structured-output-schema",
                ContractRunner(antigravity_envelope(
                    critic_payload(overall_risk="unsupported")
                )),
                AntigravityCriticStructuredOutputError,
                "critic_provider_structured_output_invalid",
            ),
        )
        for name, runner, error_class, message in cases:
            with self.subTest(name=name), self.assertRaisesRegex(
                error_class, message
            ):
                self.review(
                    AntigravityPlanCritic(
                        self.definition(), process_runner=runner,
                    ),
                    context,
                )

    def test_structured_output_references_remain_authoritatively_validated(self):
        context = self.context()
        cases = []
        for field in ("affected_task_keys", "affected_epic_keys"):
            payload = critic_payload()
            payload["findings"][0][field] = ["unknown"]
            cases.append(payload)
        payload = critic_payload()
        payload["findings"][0]["affected_dependency_edges"] = [{
            "prerequisite_task_key": "backend-skeleton",
            "dependent_task_key": "backend-skeleton",
        }]
        cases.append(payload)
        payload = critic_payload()
        payload["command"] = "do-not-run"
        cases.append(payload)
        for payload in cases:
            with self.assertRaises(PlanCriticError):
                self.review(
                    AntigravityPlanCritic(
                        self.definition(),
                        process_runner=ContractRunner(
                            antigravity_envelope(payload),
                        ),
                    ),
                    context,
                )

    def test_provider_output_limit_is_checked_before_envelope_use(self):
        context = self.context()
        definition = replace(self.definition(), max_output_bytes=128)
        with self.assertRaisesRegex(PlanCriticError, "size"):
            self.review(
                AntigravityPlanCritic(
                    definition,
                    process_runner=ContractRunner(antigravity_envelope()),
                ),
                context,
            )

    def test_schema_carries_all_configured_limits_and_known_edge_shapes(self):
        definition = replace(
            self.definition(), max_findings=7, max_summary_chars=321,
            max_finding_chars=654,
        )
        context = replace(
            self.context(),
            known_task_keys=("api", "database"),
            known_epic_keys=("foundation", "service"),
            known_dependency_edges=(("database", "api"),),
        )
        schema = AntigravityPlanCritic(definition).build_output_schema(context)
        finding = schema["properties"]["findings"]["items"]
        properties = finding["properties"]

        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["summary"]["maxLength"], 321)
        self.assertEqual(schema["properties"]["findings"]["maxItems"], 7)
        self.assertEqual(properties["title"]["maxLength"], 300)
        self.assertEqual(properties["description"]["maxLength"], 654)
        self.assertEqual(properties["recommendation"]["maxLength"], 654)
        self.assertEqual(
            properties["category"]["enum"],
            [
                "architecture", "concurrency", "decomposition", "dependency",
                "maintainability", "risk", "validation",
            ],
        )
        self.assertEqual(
            properties["affected_dependency_edges"]["items"],
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["prerequisite_task_key", "dependent_task_key"],
                "properties": {
                    "prerequisite_task_key": {
                        "type": "string", "enum": ["api", "database"],
                    },
                    "dependent_task_key": {
                        "type": "string", "enum": ["api", "database"],
                    },
                },
            },
        )
        self.assertNotIn("from_node", properties["affected_dependency_edges"]["items"]["properties"])
        self.assertNotIn("to_node", properties["affected_dependency_edges"]["items"]["properties"])
        self.assertNotIn("edge_type", properties["affected_dependency_edges"]["items"]["properties"])

    def test_configured_timeout_reaches_existing_registry_maximum_but_not_beyond(self):
        context = self.context(); runner = ContractRunner()
        definition = replace(self.definition(), timeout_seconds=300)
        CriticRegistry([definition], default_critic=definition.name)
        self.review(
            AntigravityPlanCritic(definition, process_runner=runner), context,
        )
        execution = [
            options for argv, options in runner.calls
            if argv[-1] != "--version" and argv[1:] not in (["--version"], ["--help"])
        ]
        self.assertEqual(len(execution), 1)
        self.assertEqual(execution[0]["timeout_seconds"], 300)
        with self.assertRaises(CriticConfigError):
            CriticRegistry([replace(definition, timeout_seconds=301)])

    def test_mocked_critic_execution_leaves_target_git_tree_unchanged(self):
        context = self.context()
        project = Path(context.project_path)
        subprocess.run(["git", "init", "-q"], cwd=project, check=True)
        subprocess.run(["git", "add", "."], cwd=project, check=True)
        before = subprocess.run(
            ["git", "status", "--porcelain=v1", "--untracked-files=all"],
            cwd=project, check=True, text=True, stdout=subprocess.PIPE,
        ).stdout
        self.review(
            AntigravityPlanCritic(
                self.definition(), process_runner=ContractRunner(),
            ),
            context,
        )
        after = subprocess.run(
            ["git", "status", "--porcelain=v1", "--untracked-files=all"],
            cwd=project, check=True, text=True, stdout=subprocess.PIPE,
        ).stdout
        self.assertEqual(after, before)

    def test_prompt_is_advisory_json_only_and_contains_bounded_input(self):
        context = self.context()
        prompt = AntigravityPlanCritic.build_prompt(context)
        for phrase in (
            "NOT allowed to modify", "NOT allowed to authorize", "Return JSON only",
            "Do not output code patches", "Do not output shell commands",
            "Use only the BOUND INPUT", "Do not inspect the filesystem",
            "call tools, or run commands",
            "Do not select agents", "Do not approve or reject",
            "prerequisite_task_key", "dependent_task_key",
            "NEVER output node IDs", "from_node", "to_node", "edge_type",
        ):
            self.assertIn(phrase, prompt)
        self.assertIn(context.serialized_input, prompt)

    def test_success_accepts_canonical_dependency_edge_and_rejects_nonexistent_pair(self):
        context = replace(
            self.context(),
            known_task_keys=("backend-skeleton", "database"),
            known_dependency_edges=(("backend-skeleton", "database"),),
        )
        payload = critic_payload()
        payload["findings"][0]["affected_dependency_edges"] = [{
            "prerequisite_task_key": "backend-skeleton",
            "dependent_task_key": "database",
        }]
        result = self.review(
            AntigravityPlanCritic(
                self.definition(),
                process_runner=ContractRunner(antigravity_envelope(payload)),
            ),
            context,
        )
        self.assertEqual(result.status, PlanCriticStatus.SUCCEEDED)

        payload["findings"][0]["affected_dependency_edges"] = [{
            "prerequisite_task_key": "database",
            "dependent_task_key": "backend-skeleton",
        }]
        with self.assertRaises(PlanCriticError):
            self.review(
                AntigravityPlanCritic(
                    self.definition(),
                    process_runner=ContractRunner(antigravity_envelope(payload)),
                ),
                context,
            )

    def test_unsupported_version_and_process_failure_are_fail_safe(self):
        context = self.context()
        with self.assertRaises(PlanCriticError):
            self.review(
                AntigravityPlanCritic(
                    self.definition(), process_runner=ContractRunner(version="9.9.9"),
                ),
                context,
            )
        with self.assertRaisesRegex(PlanCriticError, "timeout"):
            self.review(
                AntigravityPlanCritic(
                    self.definition(), process_runner=ContractRunner(failure="timeout"),
                ),
                context,
            )

    def test_read_only_detection_requires_structured_output_help_contract(self):
        context = self.context()
        for token in ("json", "--json-schema"):
            with self.subTest(token=token), self.assertRaises(PlanCriticError):
                self.review(
                    AntigravityPlanCritic(
                        self.definition(),
                        process_runner=ContractRunner(omit_help_token=token),
                    ),
                    context,
                )

    def test_installed_parser_and_builder_deliver_prompt_after_print(self):
        executable = installed_agy("1.5.25")
        if executable is None:
            self.skipTest("No installed agy at the pinned version 1.5.25")
        context = self.context()
        definition = replace(self.definition(), executable=str(executable))
        critic = AntigravityPlanCritic(definition)
        environment = critic.sanitized_environment()
        adapter = AntigravityAdapter(
            definition.name, "Antigravity Plan Critic", str(executable),
            definition.timeout_seconds,
        )
        capability = adapter.detect_read_only(
            environment=environment, inherit_environment=False,
        )
        self.assertTrue(capability.supported, capability.reason)
        self.assertEqual(capability.version, "1.5.25")
        prompt = critic.build_prompt(context)
        access = WorkspaceAccessPolicy.for_workspace(
            Path(context.project_path), mutation_required=False,
        )
        argv = critic.build_structured_command(
            str(executable), prompt, critic.build_output_schema(context),
            Path(context.project_path), access,
        )
        self.assertEqual(argv[argv.index("--print") + 1], prompt)
        self.assertEqual(argv[-1], prompt)


if __name__ == "__main__":
    unittest.main()
