import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from fastapi import HTTPException

from fakes import FakeAdapter
from virtuoso.agents.base import AgentCapability
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.analyzers.registry import (
    AnalyzerConfigError,
    AnalyzerDefinition,
    AnalyzerRegistry,
)
from virtuoso.analyzers.cli import ConfiguredCliRequirementAnalyzer
from virtuoso.core.analyzer import (
    AnalyzerContext,
    AnalyzerExecutionError,
    AnalyzerResultError,
    TaskRequirementAnalyzer,
    parse_structured_suggestion,
)
from virtuoso.core.authorization import (
    AuthorizationDenied,
    AuthorizationService,
    Capability,
    Principal,
    PrincipalGrant,
    PrincipalSource,
    PrincipalType,
    StaticAuthorizationPolicy,
)
from virtuoso.core.models import ExecutionResult, TaskStatus
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.validation import ValidationCheck, ValidationPipeline, ValidationProfile
from virtuoso.gateways.telegram import _format_task
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.configuration import Settings
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.suggestion_store import SuggestionStore
from virtuoso.storage.task_store import InvalidTaskTransition, TaskStore
from virtuoso.vcs.worktree import GitWorktreeManager


def agent_definition(key, capabilities):
    return AgentDefinition(
        key=key,
        adapter_path="tests.fakes:FakeAdapter",
        display_name=key,
        enabled=True,
        executable="fake",
        timeout_seconds=1,
        capabilities=tuple(AgentTaskCapability(item) for item in capabilities),
        priority=50,
    )


class AvailableAdapter(FakeAdapter):
    def detect(self):
        return AgentCapability(True, "fake", "fake-1", True)


class WritingAdapter(AvailableAdapter):
    def __init__(self, key):
        super().__init__(key, [])

    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        (Path(execution_path) / "implemented.txt").write_text("done\n", encoding="utf-8")
        return ExecutionResult(True, self.key, 0, stdout="done")


class FakeAnalyzer(TaskRequirementAnalyzer):
    name = "fake"
    version = "fake-1"

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = 0

    def analyze(self, context):
        self.calls += 1
        output = self.outputs.pop(0)
        if isinstance(output, Exception):
            raise output
        return parse_structured_suggestion(
            output,
            context,
            analyzer=self.name,
            analyzer_version=self.version,
        )


def output(
    required=("code.modify",),
    preferred=("test.write",),
    kind="bug_fix",
    confidence=0.9,
    reason="Modify the implementation and cover the change.",
):
    return json.dumps(
        {
            "schema_version": 1,
            "required_capabilities": list(required),
            "preferred_capabilities": list(preferred),
            "task_kind": kind,
            "confidence": confidence,
            "reason": reason,
        }
    )


def analyzer_registry(analyzer):
    definition = AnalyzerDefinition(
        name="fake",
        adapter_path="virtuoso.analyzers.cli:ConfiguredCliRequirementAnalyzer",
        enabled=True,
        executable=sys.executable,
        arguments=("{prompt}",),
        timeout_seconds=2,
        version="fake-1",
    )
    registry = AnalyzerRegistry([definition], default_analyzer="fake")
    registry.register_instance(definition, analyzer)
    return registry


def agent_registry(*, writing=False):
    codex = agent_definition("codex", ["code.modify", "test.write", "code.debug"])
    claude = agent_definition("claude", ["code.modify"])
    registry = AgentRegistry([codex, claude], default_agent="codex")
    adapter = WritingAdapter("codex") if writing else AvailableAdapter(
        "codex", [ExecutionResult(True, "codex", 0, stdout="done")] * 4
    )
    registry.register_instance(codex, adapter)
    registry.register_instance(
        claude,
        WritingAdapter("claude") if writing else AvailableAdapter(
            "claude", [ExecutionResult(True, "claude", 0, stdout="done")] * 4
        ),
    )
    return registry


class AdvisoryAnalyzerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.operator = Principal.local_operator()

    def tearDown(self):
        self.temporary.cleanup()

    def service(self, outputs, **overrides):
        analyzer = FakeAnalyzer(outputs)
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=overrides.pop("agent_registry", agent_registry()),
            analyzer_registry=analyzer_registry(analyzer),
            **overrides,
        )
        return service, analyzer

    def context(self):
        return AnalyzerContext(
            "task_1",
            "demo",
            "Fix it",
            {},
            tuple(AgentTaskCapability),
            "sha256:" + "a" * 64,
        )

    def test_strict_structured_output_accepts_valid_and_rejects_invalid(self):
        suggestion = parse_structured_suggestion(
            output(), self.context(), analyzer="fake", analyzer_version="1"
        )
        self.assertEqual(suggestion.status.value, "generated")
        self.assertEqual(suggestion.suggested_task_kind.value, "bug_fix")
        invalid = (
            "not-json",
            json.dumps({"schema_version": 1, "extra": True}),
            output(required=("database.design",)),
            output(required=("code.modify", "code.modify")),
            output(required=("code.modify",), preferred=("code.modify",)),
            output(kind="invented"),
            output(confidence=1.1),
            output(reason=""),
            # Missing capability fields reach parse_agent_capabilities as
            # None; the resulting TypeError must surface as AnalyzerResultError.
            json.dumps({key: value for key, value in json.loads(output()).items() if key != "required_capabilities"}),
            json.dumps({key: value for key, value in json.loads(output()).items() if key != "preferred_capabilities"}),
        )
        for raw in invalid:
            with self.subTest(raw=raw[:50]):
                with self.assertRaises(AnalyzerResultError):
                    parse_structured_suggestion(
                        raw, self.context(), analyzer="fake", analyzer_version="1"
                    )

    def test_analyzer_config_is_separate_strict_and_disabled_by_default(self):
        path = self.root / "analyzers.json"
        path.write_text(
            json.dumps({"schema_version": 1, "default_analyzer": None, "analyzers": {}}),
            encoding="utf-8",
        )
        registry = AnalyzerRegistry.from_file(path)
        self.assertEqual(registry.keys(), ())
        with self.assertRaises(AnalyzerConfigError):
            registry.get()
        path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "default_analyzer": "bad",
                    "analyzers": {
                        "bad": {
                            "adapter": "virtuoso.analyzers.cli:ConfiguredCliRequirementAnalyzer",
                            "enabled": True,
                            "executable": "tool",
                            "arguments": ["--prompt"],
                            "timeout_seconds": 1,
                            "version": "1",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(AnalyzerConfigError, "prompt placeholder"):
            AnalyzerRegistry.from_file(path)

    def test_cli_adapter_uses_argv_process_runner_and_bounds_failure(self):
        context = self.context()
        invalid_definition = AnalyzerDefinition(
            "invalid",
            "virtuoso.analyzers.cli:ConfiguredCliRequirementAnalyzer",
            True,
            sys.executable,
            ("-c", "print('not-json')", "{prompt}"),
            2,
            "python-test",
        )
        invalid = ConfiguredCliRequirementAnalyzer(invalid_definition)
        with self.assertRaises(AnalyzerResultError):
            invalid.analyze(context)
        timeout_definition = AnalyzerDefinition(
            "timeout",
            "virtuoso.analyzers.cli:ConfiguredCliRequirementAnalyzer",
            True,
            sys.executable,
            ("-c", "import time; time.sleep(1)", "{prompt}"),
            0.05,
            "python-test",
        )
        timeout = ConfiguredCliRequirementAnalyzer(timeout_definition)
        with self.assertRaisesRegex(AnalyzerExecutionError, "timeout"):
            timeout.analyze(context)
        prompt = invalid._prompt(context)
        self.assertNotIn("authorization.json", prompt)
        self.assertNotIn("TOKEN=", prompt)

    def test_generated_even_confidence_one_is_advisory_and_multiple_are_immutable(self):
        service, _ = self.service([output(confidence=1.0), output(kind="feature")])
        task = service.submit_task("work", project_name="demo", agent="auto")
        first = service.analyze_task_requirements(
            "demo", task.task_id, principal=self.operator
        )
        state = service.get_task("demo", task.task_id).state
        self.assertEqual(state.required_capabilities, [])
        self.assertIsNone(state.accepted_requirement_suggestion_id)
        second = service.analyze_task_requirements(
            "demo", task.task_id, principal=self.operator
        )
        self.assertNotEqual(first.suggestion_id, second.suggestion_id)
        records, decisions, _ = SuggestionStore(
            ProjectStore.from_name(self.projects, "demo")
        ).scan(task.task_id)
        self.assertEqual(len(records), 2)
        self.assertEqual(decisions, [])

    def test_accept_applies_metadata_and_preserves_advisory_provenance(self):
        service, analyzer = self.service(
            [output(required=("code.modify", "test.write"), preferred=("code.debug",))]
        )
        task = service.submit_task("fix and test", project_name="demo", agent="auto")
        suggestion = service.analyze_task_requirements(
            "demo", task.task_id, principal=self.operator
        )
        preview = service.preview_requirement_suggestion(
            "demo", task.task_id, suggestion.suggestion_id, principal=self.operator
        )
        self.assertEqual(preview["routing"]["selected_agent"], "codex")
        self.assertFalse(preview["persisted"])
        service.decide_requirement_suggestion(
            "demo", task.task_id, suggestion.suggestion_id, "accepted", principal=self.operator
        )
        state = service.get_task("demo", task.task_id).state
        self.assertEqual(set(state.required_capabilities), {"code.modify", "test.write"})
        self.assertEqual(analyzer.calls, 1)
        service.execute_task("demo", task.task_id)
        detail = service.get_task("demo", task.task_id)
        resolution = detail.requirement_resolutions[-1]
        self.assertEqual(resolution.composition_version, 1)
        self.assertTrue(
            any(
                source.source == f"accepted_advisory:{suggestion.suggestion_id}"
                for source in resolution.sources
            )
        )
        self.assertEqual(detail.routings[-1].requirement_resolution_id, resolution.resolution_id)
        self.assertEqual(analyzer.calls, 1)

    def test_modify_preserves_original_and_reject_has_zero_effect(self):
        service, _ = self.service([output(), output(kind="documentation")])
        modified_task = service.submit_task("modify", project_name="demo", agent="auto")
        suggestion = service.analyze_task_requirements(
            "demo", modified_task.task_id, principal=self.operator
        )
        decision = service.decide_requirement_suggestion(
            "demo",
            modified_task.task_id,
            suggestion.suggestion_id,
            "modified",
            principal=self.operator,
            required_capabilities=["code.modify", "test.write"],
            preferred_capabilities=["code.debug"],
            reason="Tests are mandatory here.",
        )
        original = SuggestionStore(
            ProjectStore.from_name(self.projects, "demo")
        ).get(modified_task.task_id, suggestion.suggestion_id)
        self.assertEqual(original.suggested_required_capabilities, (AgentTaskCapability.CODE_MODIFY,))
        self.assertEqual(decision.status.value, "modified")
        self.assertEqual(
            set(service.get_task("demo", modified_task.task_id).state.required_capabilities),
            {"code.modify", "test.write"},
        )

        rejected_task = service.submit_task(
            "reject", project_name="demo", agent="auto", required_capabilities=["code.modify"]
        )
        rejected = service.analyze_task_requirements(
            "demo", rejected_task.task_id, principal=self.operator
        )
        service.decide_requirement_suggestion(
            "demo",
            rejected_task.task_id,
            rejected.suggestion_id,
            "rejected",
            principal=self.operator,
            reason="Not relevant",
        )
        state = service.get_task("demo", rejected_task.task_id).state
        self.assertEqual(state.required_capabilities, ["code.modify"])
        self.assertIsNone(state.accepted_requirement_suggestion_id)
        service.execute_task("demo", rejected_task.task_id)
        resolution = service.get_task("demo", rejected_task.task_id).requirement_resolutions[-1]
        self.assertFalse(any("accepted_advisory" in source.source for source in resolution.sources))

    def test_stale_and_claimed_suggestions_cannot_change_task(self):
        service, _ = self.service([output(), output()])
        task = service.submit_task("old text", project_name="demo", agent="auto")
        stale = service.analyze_task_requirements(
            "demo", task.task_id, principal=self.operator
        )
        service.amend_task_requirements(
            "demo",
            task.task_id,
            principal=self.operator,
            task_description="new text",
        )
        with self.assertRaisesRegex(InvalidTaskTransition, "stale"):
            service.decide_requirement_suggestion(
                "demo", task.task_id, stale.suggestion_id, "accepted", principal=self.operator
            )
        self.assertIsNone(service.get_task("demo", task.task_id).state.accepted_requirement_suggestion_id)

        claimed_task = service.submit_task("claim", project_name="demo", agent="auto")
        generated = service.analyze_task_requirements(
            "demo", claimed_task.task_id, principal=self.operator
        )
        TaskStore(ProjectStore.from_name(self.projects, "demo")).claim_for_execution(
            claimed_task.task_id
        )
        with self.assertRaisesRegex(InvalidTaskTransition, "before the first claim"):
            service.decide_requirement_suggestion(
                "demo",
                claimed_task.task_id,
                generated.suggestion_id,
                "accepted",
                principal=self.operator,
            )

    def test_adapter_suggestion_without_event_id_is_rejected_as_failed(self):
        # Analyzer adapters are loaded from config, so a third-party adapter
        # can return a suggestion whose event_id is None.
        class MissingEventIdAnalyzer(FakeAnalyzer):
            def analyze(self, context):
                return replace(super().analyze(context), event_id=None)

        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=agent_registry(),
            analyzer_registry=analyzer_registry(MissingEventIdAnalyzer([output()])),
        )
        task = service.submit_task("work", project_name="demo", agent="auto")
        suggestion = service.analyze_task_requirements(
            "demo", task.task_id, principal=self.operator
        )
        self.assertEqual(suggestion.status.value, "failed")
        self.assertIn("identity", suggestion.failure_reason)
        self.assertTrue(suggestion.event_id)
        project = ProjectStore.from_name(self.projects, "demo")
        events = [
            item for item in read_audit_log(project.log_path)
            if str(item.get("event", item.get("name", ""))).startswith("requirement")
        ]
        self.assertTrue(events)
        self.assertTrue(all(item.get("event_id") for item in events))

    def test_analyzer_failure_is_durable_and_does_not_block_execution(self):
        for failure in (
            AnalyzerExecutionError("timeout"),
            AnalyzerResultError("invalid JSON"),
        ):
            with self.subTest(failure=str(failure)):
                service, _ = self.service([failure])
                project_name = "demo" + str(len(list(self.projects.glob("demo*"))))
                task = service.submit_task("work", project_name=project_name, agent="auto")
                suggestion = service.analyze_task_requirements(
                    project_name, task.task_id, principal=self.operator
                )
                self.assertEqual(suggestion.status.value, "failed")
                self.assertLessEqual(len(suggestion.failure_reason), 500)
                outcome = service.execute_task(project_name, task.task_id)
                self.assertTrue(outcome.success)
                self.assertEqual(
                    service.get_task(project_name, task.task_id).state.status,
                    TaskStatus.SUCCEEDED,
                )

    def test_service_authorization_denies_viewer_and_agent_decisions(self):
        viewer = Principal(
            "operator:viewer", PrincipalType.OPERATOR, "Viewer", PrincipalSource.CLI, True
        )
        agent = Principal(
            "agent:codex", PrincipalType.AGENT, "Codex", PrincipalSource.AGENT, True
        )
        roles = {
            "viewer": frozenset({Capability.TASK_READ}),
            "misconfigured-agent": frozenset(
                {Capability.REQUIREMENTS_ANALYZE, Capability.REQUIREMENTS_DECIDE}
            ),
            "operator": frozenset(
                {Capability.REQUIREMENTS_ANALYZE, Capability.REQUIREMENTS_DECIDE}
            ),
        }
        operator = self.operator
        authorization = AuthorizationService(
            StaticAuthorizationPolicy(
                schema_version=1,
                roles=roles,
                grants={
                    viewer.principal_id: PrincipalGrant(viewer, ("viewer",), frozenset({"*"})),
                    agent.principal_id: PrincipalGrant(agent, ("misconfigured-agent",), frozenset({"*"})),
                    operator.principal_id: PrincipalGrant(operator, ("operator",), frozenset({"*"})),
                },
                policy_id="analyzer-auth-test",
            )
        )
        service, _ = self.service([output()], authorization=authorization)
        task = service.submit_task("work", project_name="demo", agent="auto")
        for principal in (viewer, agent):
            with self.subTest(principal=principal.principal_id):
                with self.assertRaises(AuthorizationDenied):
                    service.analyze_task_requirements(
                        "demo", task.task_id, principal=principal
                    )
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
            web_principal=viewer.principal_id,
        )
        web = create_app(settings=settings, service=service)
        analyze_endpoint = next(
            route.endpoint
            for route in web.routes
            if route.path == "/tasks/{project}/{task_id}/suggestions/analyze"
            and "POST" in route.methods
        )
        with self.assertRaises(HTTPException) as denied:
            analyze_endpoint("demo", task.task_id, "fake")
        self.assertEqual(denied.exception.status_code, 403)
        suggestion = service.analyze_task_requirements(
            "demo", task.task_id, principal=operator
        )
        with self.assertRaises(AuthorizationDenied):
            service.decide_requirement_suggestion(
                "demo", task.task_id, suggestion.suggestion_id, "accepted", principal=agent
            )
        self.assertIsNone(service.get_task("demo", task.task_id).state.accepted_requirement_suggestion_id)

    def test_web_controls_escape_output_and_telegram_is_read_only(self):
        service, _ = self.service(
            [output(reason="<script>alert(1)</script>")]
        )
        task = service.submit_task("work", project_name="demo", agent="auto")
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
        )
        app = create_app(settings=settings, service=service)

        def endpoint(path, method="GET"):
            for route in app.routes:
                if route.path == path and method in getattr(route, "methods", set()):
                    return route.endpoint
            raise AssertionError(path)

        generated = endpoint(
            "/tasks/{project}/{task_id}/suggestions/analyze", "POST"
        )("demo", task.task_id, "fake")
        preview = endpoint(
            "/tasks/{project}/{task_id}/suggestions/{suggestion_id}/preview"
        )("demo", task.task_id, generated["suggestion_id"])
        self.assertFalse(preview["persisted"])
        self.assertFalse((self.projects / "demo" / ".ai" / "tasks" / task.task_id / "routing").exists())
        dashboard = endpoint("/")()
        self.assertIn("Requirement Suggestions", dashboard)
        self.assertIn("Analyze Requirements", dashboard)
        self.assertIn("Modify &amp; Accept", dashboard)
        self.assertNotIn("<script>alert(1)</script>", dashboard)
        self.assertIn("&lt;script&gt;", dashboard)
        detail = endpoint("/tasks/{project}/{task_id}")("demo", task.task_id)
        telegram = _format_task(detail)
        self.assertIn("Advisory suggestion: generated", telegram)

    def test_positive_and_rejected_real_git_smokes(self):
        project = ProjectStore.from_name(self.projects, "smoke")
        (project.project_path / ".gitignore").write_text(".ai/\n", encoding="utf-8")
        (project.project_path / "base.txt").write_text("base\n", encoding="utf-8")
        for arguments in (
            ("init",),
            ("config", "user.name", "Analyzer Smoke"),
            ("config", "user.email", "analyzer@example.invalid"),
            ("add", "."),
            ("commit", "-m", "base"),
        ):
            result = subprocess.run(
                ["git", *arguments], cwd=project.project_path, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        manager = GitWorktreeManager(self.projects, self.projects / ".virtuoso" / "worktrees")
        validation = ValidationPipeline(
            ValidationProfile(
                "analyzer-smoke",
                [
                    ValidationCheck(
                        "pass",
                        [sys.executable, "-c", "raise SystemExit(0)"],
                        5,
                        True,
                        "task_workspace",
                        {},
                    )
                ],
            ),
            manager,
        )
        service, analyzer = self.service(
            [
                output(
                    required=("code.modify", "test.write"),
                    preferred=("code.debug",),
                ),
                output(required=("test.write",), preferred=()),
            ],
            agent_registry=agent_registry(writing=True),
            workspace_mode="worktree",
            workspace_manager=manager,
            validation_pipeline=validation,
        )
        accepted_task = service.submit_task(
            "Fix the current implementation and add regression tests.",
            project_name="smoke",
            agent="auto",
        )
        accepted = service.analyze_task_requirements(
            "smoke", accepted_task.task_id, principal=self.operator
        )
        service.decide_requirement_suggestion(
            "smoke", accepted_task.task_id, accepted.suggestion_id, "accepted", principal=self.operator
        )
        self.assertTrue(service.execute_task("smoke", accepted_task.task_id).success)
        detail = service.get_task("smoke", accepted_task.task_id)
        workspace = detail.workspaces[-1]
        self.assertEqual(detail.validations[-1].status.value, "passed")
        snapshot = service.snapshot_workspace("smoke", workspace.workspace_id, principal=self.operator)
        self.assertTrue(snapshot.commit)
        review = service.review_task(
            "smoke", accepted_task.task_id, "accepted", principal=self.operator
        )
        self.assertEqual(review.status.value, "accepted")
        self.assertEqual(analyzer.calls, 1)
        self.assertIsNone(detail.publishes[-1] if detail.publishes else None)

        rejected_task = service.submit_task("Document behavior", project_name="smoke", agent="auto")
        rejected = service.analyze_task_requirements(
            "smoke", rejected_task.task_id, principal=self.operator
        )
        service.decide_requirement_suggestion(
            "smoke", rejected_task.task_id, rejected.suggestion_id, "rejected", principal=self.operator
        )
        self.assertTrue(service.execute_task("smoke", rejected_task.task_id).success)
        rejected_detail = service.get_task("smoke", rejected_task.task_id)
        self.assertEqual(
            [item.value for item in rejected_detail.requirement_resolutions[-1].required_capabilities],
            ["code.modify"],
        )
        self.assertEqual(analyzer.calls, 2)
        audit = read_audit_log(project.log_path)
        self.assertTrue(any(item.get("event") == "requirements.suggestion_accepted" for item in audit))
        self.assertTrue(any(item.get("event") == "requirements.suggestion_rejected" for item in audit))


if __name__ == "__main__":
    unittest.main()
