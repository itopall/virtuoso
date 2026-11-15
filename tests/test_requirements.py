import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from fakes import FakeAdapter
from virtuoso.agents.base import AgentCapability
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.authorization import Principal
from virtuoso.core.models import ExecutionResult, TaskStatus
from virtuoso.core.requirements import (
    CompositeTaskRequirementResolver,
    TaskRequirementContext,
)
from virtuoso.core.routing import AgentRouter, RoutingRequest
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.supervisor import TaskSupervisor
from virtuoso.core.validation import ValidationCheck, ValidationPipeline, ValidationProfile
from virtuoso.gateways.telegram import _format_task
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.configuration import Settings
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.requirement_store import RequirementStore
from virtuoso.storage.routing_policy import (
    ProjectRoutingPolicyError,
    ProjectRoutingPolicyLoader,
)
from virtuoso.storage.routing_store import RoutingStore
from virtuoso.storage.task_store import InvalidTaskTransition, TaskStore
from virtuoso.vcs.worktree import GitWorktreeManager


def definition(key, capabilities, priority=50):
    return AgentDefinition(
        key=key,
        adapter_path="tests.fakes:FakeAdapter",
        display_name=key,
        enabled=True,
        executable="fake",
        timeout_seconds=1,
        capabilities=tuple(AgentTaskCapability(item) for item in capabilities),
        priority=priority,
    )


class AvailableAdapter(FakeAdapter):
    def detect(self):
        return AgentCapability(True, "fake", "fake-1", True)


class WritingAdapter(AvailableAdapter):
    def __init__(self, key):
        super().__init__(key, [])

    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        time.sleep(0.03)
        (Path(execution_path) / f"selected-{self.key}.txt").write_text(
            self.key, encoding="utf-8"
        )
        return ExecutionResult(True, self.key, 0, stdout="done")


def registry_with(*entries):
    registry = AgentRegistry(
        [item[0] for item in entries], default_agent=entries[0][0].key
    )
    for selected, adapter in entries:
        registry.register_instance(selected, adapter)
    return registry


def write_policy(project, **overrides):
    payload = {
        "schema_version": 1,
        "required_capabilities": [],
        "preferred_capabilities": [],
        "preferred_agents": [],
        "excluded_agents": [],
    }
    payload.update(overrides)
    (project.project_ai_dir / "routing.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


class RequirementResolutionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.a = definition("a", ["code.modify", "test.write"], priority=50)
        self.b = definition(
            "b", ["code.modify", "test.write", "architecture.analyze"], priority=50
        )

    def tearDown(self):
        self.temporary.cleanup()

    def registry(self, a_results=(), b_results=()):
        return registry_with(
            (self.a, AvailableAdapter("a", list(a_results))),
            (self.b, AvailableAdapter("b", list(b_results))),
        )

    def resolve(self, project, registry, **context):
        return CompositeTaskRequirementResolver(
            ProjectRoutingPolicyLoader(project, registry)
        ).resolve(
            TaskRequirementContext(
                task_id=context.get("task_id", "task_1"),
                project=project.project_name,
                outer_attempt=context.get("outer_attempt", 1),
                required_capabilities=tuple(
                    AgentTaskCapability(item)
                    for item in context.get("required", ())
                ),
                preferred_capabilities=tuple(
                    AgentTaskCapability(item)
                    for item in context.get("preferred", ())
                ),
                excluded_agents=tuple(context.get("excluded", ())),
            )
        )

    def test_missing_policy_and_metadata_use_safe_default(self):
        project = ProjectStore.from_name(self.projects, "demo")
        resolved = self.resolve(project, self.registry())
        self.assertEqual(
            resolved.required_capabilities,
            (AgentTaskCapability.CODE_MODIFY,),
        )
        self.assertIsNone(resolved.policy_fingerprint)
        self.assertEqual(resolved.sources[0].source, "system_default")

    def test_project_and_task_metadata_merge_with_traceable_sources(self):
        project = ProjectStore.from_name(self.projects, "demo")
        write_policy(
            project,
            required_capabilities=["test.write"],
            preferred_capabilities=["architecture.analyze"],
            preferred_agents=["b"],
            excluded_agents=["a"],
        )
        resolved = self.resolve(
            project,
            self.registry(),
            required=["code.modify"],
            preferred=["test.write"],
        )
        self.assertEqual(
            set(resolved.required_capabilities),
            {AgentTaskCapability.CODE_MODIFY, AgentTaskCapability.TEST_WRITE},
        )
        self.assertEqual(
            set(resolved.preferred_capabilities),
            {
                AgentTaskCapability.ARCHITECTURE_ANALYZE,
                AgentTaskCapability.TEST_WRITE,
            },
        )
        self.assertEqual(resolved.preferred_agents, ("b",))
        self.assertEqual(resolved.excluded_agents, ("a",))
        self.assertTrue(resolved.policy_fingerprint.startswith("sha256:"))
        origins = {(item.value, item.source) for item in resolved.sources}
        self.assertIn(("test.write", "project_policy"), origins)
        self.assertIn(("code.modify", "task_metadata"), origins)

    def test_policy_validation_rejects_typos_duplicates_auto_and_unknown_agents(self):
        project = ProjectStore.from_name(self.projects, "demo")
        registry = self.registry()
        invalid = (
            {"required_capabilities": ["code.modfy"]},
            {"preferred_capabilities": ["test.write", "test.write"]},
            {"preferred_agents": ["auto"]},
            {"excluded_agents": ["missing"]},
            {"schema_version": 2},
        )
        for override in invalid:
            with self.subTest(override=override):
                write_policy(project, **override)
                with self.assertRaises(ProjectRoutingPolicyError):
                    ProjectRoutingPolicyLoader(project, registry).load()

    def test_preferred_agent_bonus_never_overrides_eligibility(self):
        project = ProjectStore.from_name(self.projects, "demo")
        registry = self.registry()
        write_policy(project, preferred_agents=["b"])
        resolution = self.resolve(project, registry, required=["code.modify"])
        selected = AgentRouter(registry).route(
            RoutingRequest(
                "task_1",
                "demo",
                "auto",
                resolution.required_capabilities,
                resolution.preferred_capabilities,
                resolution.excluded_agents,
                resolution.preferred_agents,
                resolution.resolution_id,
            ),
            attempt=1,
        )
        self.assertEqual(selected.selected_agent, "b")

        only_a = AgentTaskCapability.CODE_DEBUG
        capable_a = definition("a", ["code.modify", "code.debug"])
        incapable_b = definition("b", ["code.modify"])
        constrained = registry_with(
            (capable_a, AvailableAdapter("a", [])),
            (incapable_b, AvailableAdapter("b", [])),
        )
        resolution = CompositeTaskRequirementResolver(
            ProjectRoutingPolicyLoader(project, constrained)
        ).resolve(
            TaskRequirementContext(
                "task_2", "demo", 1, required_capabilities=(only_a,)
            )
        )
        decision = AgentRouter(constrained).route(
            RoutingRequest(
                "task_2",
                "demo",
                "auto",
                resolution.required_capabilities,
                preferred_agents=resolution.preferred_agents,
            ),
            attempt=1,
        )
        self.assertEqual(decision.selected_agent, "a")

    def test_project_exclusion_blocks_auto_and_explicit_selection(self):
        project = ProjectStore.from_name(self.projects, "demo")
        write_policy(project, excluded_agents=["a"])
        registry = self.registry()
        resolution = self.resolve(project, registry, required=["code.modify"])
        for requested in ("auto", "a"):
            with self.subTest(requested=requested):
                decision = AgentRouter(registry).route(
                    RoutingRequest(
                        "task_1",
                        "demo",
                        requested,
                        resolution.required_capabilities,
                        excluded_agents=resolution.excluded_agents,
                    ),
                    attempt=1,
                )
                if requested == "auto":
                    self.assertEqual(decision.selected_agent, "b")
                else:
                    self.assertIsNone(decision.selected_agent)

    def test_preview_matches_execution_without_persisting_preview(self):
        project = ProjectStore.from_name(self.projects, "demo")
        write_policy(project, preferred_agents=["b"])
        registry = self.registry(
            b_results=[ExecutionResult(True, "b", 0, stdout="done")]
        )
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
        )
        before = set(project.tasks_dir.iterdir())
        preview = service.preview_routing(
            "demo", required_capabilities=["code.modify"]
        )
        self.assertEqual(preview["routing"]["selected_agent"], "b")
        self.assertFalse(preview["persisted"])
        self.assertEqual(set(project.tasks_dir.iterdir()), before)
        submission = service.submit_task(
            "work",
            project_name="demo",
            agent="auto",
            required_capabilities=["code.modify"],
        )
        service.execute_task("demo", submission.task_id)
        self.assertEqual(
            service.get_task("demo", submission.task_id).state.selected_agent, "b"
        )

    def test_amend_before_claim_is_audited_and_after_claim_is_rejected(self):
        registry = self.registry()
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
        )
        submission = service.submit_task("work", project_name="demo", agent="auto")
        amended = service.amend_task_requirements(
            "demo",
            submission.task_id,
            principal=Principal.local_operator(),
            required_capabilities=["test.write"],
            preferred_capabilities=["architecture.analyze"],
            excluded_agents=["a"],
        )
        self.assertEqual(amended.state.required_capabilities, ["test.write"])
        project = ProjectStore.from_name(self.projects, "demo")
        events = read_audit_log(project.log_path, project="demo")
        self.assertEqual(
            len([item for item in events if item["event"] == "task.requirements_amended"]),
            1,
        )
        TaskStore(project).claim_for_execution(submission.task_id)
        with self.assertRaises(InvalidTaskTransition):
            service.amend_task_requirements(
                "demo",
                submission.task_id,
                principal=Principal.local_operator(),
                required_capabilities=["code.modify"],
            )

    def test_retry_reloads_policy_and_preserves_resolution_history(self):
        registry = self.registry(
            a_results=[ExecutionResult(False, "a", 2, stderr="fail", error_type="nonzero_exit")],
            b_results=[ExecutionResult(True, "b", 0, stdout="done")],
        )
        project = ProjectStore.from_name(self.projects, "demo")
        write_policy(project, preferred_agents=["a"])
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
        )
        submission = service.submit_task("work", project_name="demo", agent="auto")
        self.assertFalse(service.execute_task("demo", submission.task_id).success)
        write_policy(project, preferred_agents=["b"])
        service.retry_task("demo", submission.task_id)
        self.assertTrue(service.execute_task("demo", submission.task_id).success)
        detail = service.get_task("demo", submission.task_id)
        self.assertEqual(
            [item.preferred_agents for item in detail.requirement_resolutions],
            [("a",), ("b",)],
        )
        self.assertNotEqual(
            detail.requirement_resolutions[0].policy_fingerprint,
            detail.requirement_resolutions[1].policy_fingerprint,
        )
        self.assertEqual([item.selected_agent for item in detail.routings], ["a", "b"])

    def test_rework_resolves_again_and_preserves_history(self):
        registry = self.registry(
            a_results=[
                ExecutionResult(True, "a", 0, stdout="first"),
                ExecutionResult(True, "a", 0, stdout="second"),
            ]
        )
        project = ProjectStore.from_name(self.projects, "demo")
        write_policy(project, preferred_agents=["a"])
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
        )
        submission = service.submit_task("work", project_name="demo", agent="auto")
        self.assertTrue(service.execute_task("demo", submission.task_id).success)
        TaskStore(project).requeue_for_review(submission.task_id, "try again")
        self.assertTrue(service.execute_task("demo", submission.task_id).success)
        detail = service.get_task("demo", submission.task_id)
        self.assertEqual(len(detail.requirement_resolutions), 2)
        self.assertEqual(len(detail.routings), 2)

    def test_invalid_project_policy_blocks_only_that_project(self):
        registry = self.registry(
            a_results=[ExecutionResult(True, "a", 0, stdout="done")]
        )
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
        )
        bad = ProjectStore.from_name(self.projects, "bad")
        (bad.project_ai_dir / "routing.json").write_text("{bad", encoding="utf-8")
        bad_task = service.submit_task("bad", project_name="bad", agent="auto")
        good_task = service.submit_task("good", project_name="good", agent="auto")
        bad_result = service.execute_task("bad", bad_task.task_id)
        good_result = service.execute_task("good", good_task.task_id)
        self.assertEqual(bad_result.result.error_type, "requirement_resolution_failed")
        self.assertTrue(good_result.success)
        self.assertEqual(service.get_task("bad", bad_task.task_id).state.status, TaskStatus.BLOCKED)
        self.assertTrue(
            any(item["record_type"] == "routing_policy" for item in service.list_issues())
        )

    def test_resolution_and_routing_links_reconcile_only_when_unambiguous(self):
        registry = self.registry()
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
        )
        project = ProjectStore.from_name(self.projects, "demo")
        tasks = TaskStore(project)
        task = tasks.create_task("work", agent="auto", routing_mode="automatic")
        claimed = tasks.claim_for_execution(task.state.id)
        resolution = self.resolve(
            project,
            registry,
            task_id=task.state.id,
            outer_attempt=claimed.state.attempt + 1,
        )
        RequirementStore(project).create(resolution)
        decision = AgentRouter(registry).route(
            RoutingRequest(
                task.state.id,
                "demo",
                "auto",
                resolution.required_capabilities,
                requirement_resolution_id=resolution.resolution_id,
            ),
            attempt=resolution.outer_attempt,
        )
        RoutingStore(project).create(decision)
        reconciled = service.reconcile_requirement_routing_links("demo")
        self.assertEqual(len(reconciled), 1)
        state = tasks.get_task(task.state.id).state
        self.assertEqual(state.requirement_resolution_id, resolution.resolution_id)
        self.assertEqual(state.routing_decision_id, decision.routing_id)
        self.assertEqual(state.selected_agent, decision.selected_agent)

        ambiguous = tasks.create_task("work", agent="auto", routing_mode="automatic")
        claimed = tasks.claim_for_execution(ambiguous.state.id)
        for _ in range(2):
            RequirementStore(project).create(
                self.resolve(
                    project,
                    registry,
                    task_id=ambiguous.state.id,
                    outer_attempt=claimed.state.attempt + 1,
                )
            )
        service.reconcile_requirement_routing_links("demo")
        self.assertIsNone(tasks.get_task(ambiguous.state.id).state.requirement_resolution_id)
        self.assertTrue(
            any(
                item["record_type"] == "decision_link"
                and item["error"] == "requirement_link_ambiguous"
                for item in service.runtime.read_issues()
            )
        )

    def test_raw_task_store_rejects_invalid_capability_and_agent_metadata(self):
        project = ProjectStore.from_name(self.projects, "demo")
        tasks = TaskStore(project)
        with self.assertRaisesRegex(ValueError, "Unknown agent capability"):
            tasks.create_task("work", required_capabilities=["code.modfy"])
        with self.assertRaisesRegex(ValueError, "cannot contain auto"):
            tasks.create_task("work", excluded_agents=["auto"])
        self.assertFalse(any(project.tasks_dir.iterdir()))

    def test_web_policy_resolution_preview_and_telegram_summary(self):
        registry = self.registry(
            b_results=[ExecutionResult(True, "b", 0, stdout="done")]
        )
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
        )
        project = ProjectStore.from_name(self.projects, "demo")
        write_policy(project, preferred_agents=["b"])
        submission = service.submit_task("work", project_name="demo", agent="auto")
        service.execute_task("demo", submission.task_id)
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

        policy = endpoint("/routing/{project}/policy")("demo")
        self.assertEqual(policy["preferred_agents"], ["b"])
        preview = endpoint("/routing/{project}/preview")("demo")
        self.assertFalse(preview["persisted"])
        self.assertEqual(preview["routing"]["selected_agent"], "b")
        detail = endpoint("/tasks/{project}/{task_id}")("demo", submission.task_id)
        self.assertTrue(detail["requirement_resolution"]["resolution_id"].startswith("requirement_"))
        dashboard = endpoint("/")()
        self.assertIn("Project Routing Policies", dashboard)
        self.assertIn("sha256:", dashboard)
        telegram = _format_task(detail)
        self.assertIn("Requirements: code.modify", telegram)
        self.assertIn("Policy: sha256:", telegram)
        queued = service.submit_task("queued", project_name="demo", agent="auto")
        amended = endpoint(
            "/tasks/{project}/{task_id}/requirements", "POST"
        )(
            "demo",
            queued.task_id,
            required_capabilities="test.write",
            preferred_capabilities="architecture.analyze",
            excluded_agents="a",
        )
        self.assertEqual(amended["required_capabilities"], ["test.write"])
        (project.project_ai_dir / "routing.json").write_text(
            json.dumps({"schema_version": 1, "<script>": []}),
            encoding="utf-8",
        )
        escaped_dashboard = endpoint("/")()
        self.assertNotIn("<script>", escaped_dashboard)
        self.assertIn("&lt;script&gt;", escaped_dashboard)

    def test_real_git_project_policy_routing_smoke(self):
        codex = definition("codex", ["code.modify", "test.write"], priority=50)
        claude = definition(
            "claude",
            ["code.modify", "test.write", "architecture.analyze"],
            priority=50,
        )
        registry = registry_with(
            (codex, WritingAdapter("codex")),
            (claude, WritingAdapter("claude")),
        )
        project = ProjectStore.from_name(self.projects, "smoke")
        (project.project_path / ".gitignore").write_text(".ai/\n", encoding="utf-8")
        (project.project_path / "source.txt").write_text("base\n", encoding="utf-8")
        for arguments in (
            ("init",),
            ("config", "user.name", "Requirement Smoke"),
            ("config", "user.email", "requirement@example.invalid"),
            ("add", "."),
            ("commit", "-m", "base"),
        ):
            result = subprocess.run(
                ["git", *arguments],
                cwd=project.project_path,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        write_policy(
            project,
            required_capabilities=["test.write"],
            preferred_capabilities=["architecture.analyze"],
            preferred_agents=["claude"],
        )
        manager = GitWorktreeManager(
            self.projects, self.projects / ".virtuoso" / "worktrees"
        )
        validation = ValidationPipeline(
            ValidationProfile(
                "requirements-smoke",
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
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
            workspace_mode="worktree",
            workspace_manager=manager,
            validation_pipeline=validation,
        )
        submission = service.submit_task(
            "explicit metadata only",
            project_name="smoke",
            agent="auto",
            required_capabilities=["code.modify"],
        )
        self.assertEqual(TaskSupervisor(service).run_once(), 1)
        detail = service.get_task("smoke", submission.task_id)
        resolution = detail.requirement_resolutions[-1]
        self.assertEqual(
            set(item.value for item in resolution.required_capabilities),
            {"code.modify", "test.write"},
        )
        self.assertEqual(resolution.preferred_agents, ("claude",))
        self.assertTrue(resolution.policy_fingerprint.startswith("sha256:"))
        self.assertEqual(detail.state.selected_agent, "claude")
        self.assertEqual(detail.routings[-1].requirement_resolution_id, resolution.resolution_id)
        self.assertEqual(detail.validations[-1].status.value, "passed")
        self.assertEqual(detail.reviews[-1].status.value, "pending")
        self.assertEqual(
            (project.project_path / "source.txt").read_text(encoding="utf-8"),
            "base\n",
        )


if __name__ == "__main__":
    unittest.main()
