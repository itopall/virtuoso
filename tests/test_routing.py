import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from fakes import FakeAdapter
from virtuoso.agents.base import AgentCapability
from virtuoso.agents.capabilities import AgentTaskCapability, parse_agent_capabilities
from virtuoso.agents.registry import AgentConfigError, AgentDefinition, AgentRegistry
from virtuoso.core.authorization import Capability
from virtuoso.core.models import ExecutionResult, TaskStatus
from virtuoso.core.orchestrator import Orchestrator
from virtuoso.core.routing import AgentRouter, RoutingRequest
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.supervisor import TaskSupervisor
from virtuoso.core.validation import ValidationCheck, ValidationPipeline, ValidationProfile
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.routing_store import RoutingStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.vcs.worktree import GitWorktreeManager


def definition(key, capabilities, priority=50, enabled=True, fallback=None, fallback_on=None):
    return AgentDefinition(
        key=key,
        adapter_path="tests.fakes:FakeAdapter",
        display_name=key,
        enabled=enabled,
        executable="fake",
        timeout_seconds=1,
        fallback=fallback or [],
        fallback_on=fallback_on or [],
        capabilities=tuple(AgentTaskCapability(item) for item in capabilities),
        priority=priority,
    )


class DynamicAdapter(FakeAdapter):
    def __init__(self, key, results, available=True):
        super().__init__(key, results)
        self.available = available

    def detect(self):
        return AgentCapability(
            self.available,
            "fake" if self.available else None,
            "fake-1" if self.available else None,
            self.available,
            None if self.available else "temporarily unavailable",
        )


class RoutingWritingAdapter(DynamicAdapter):
    def __init__(self, key):
        super().__init__(key, [])

    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        time.sleep(0.05)
        (Path(execution_path) / f"selected-{self.key}.txt").write_text(
            self.key, encoding="utf-8"
        )
        return ExecutionResult(True, self.key, 0, stdout="done")


class NeverStartedAdapter(DynamicAdapter):
    def __init__(self, key):
        super().__init__(key, [])
        self.detect_calls = 0
        self.execute_calls = 0

    def detect(self):
        self.detect_calls += 1
        raise AssertionError("disabled Antigravity must not be probed")

    def execute(self, *args, **kwargs):
        self.execute_calls += 1
        raise AssertionError("disabled Antigravity must not execute")


def registry_with(*entries):
    registry = AgentRegistry([item[0] for item in entries], default_agent=entries[0][0].key)
    for selected, adapter in entries:
        registry.register_instance(selected, adapter)
    return registry


class RoutingTests(unittest.TestCase):
    def pilot_registry(self):
        """The shipped pilot policy's routing facts (enabled, capabilities,
        fallback) without its host runtime requirements (/opt paths a test
        host lacks). Since #207 the desktop policy (config/agents.json)
        differs from the pilot, so pilot routing is tested on the pilot file."""
        payload = json.loads(
            (Path(__file__).resolve().parents[1] / "config" / "agents.pilot.example.json")
            .read_text(encoding="utf-8")
        )
        for agent in payload["agents"].values():
            agent.pop("runtime_requirements", None)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "pilot-agents.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return AgentRegistry.from_file(path)

    def request(self, required, preferred=(), requested="auto", excluded=()):
        return RoutingRequest(
            "task_1",
            "demo",
            requested,
            tuple(AgentTaskCapability(item) for item in required),
            tuple(AgentTaskCapability(item) for item in preferred),
            tuple(excluded),
        )

    def test_known_capability_is_typed_and_typo_is_rejected(self):
        self.assertEqual(
            parse_agent_capabilities(["code.modify"]),
            (AgentTaskCapability.CODE_MODIFY,),
        )
        with self.assertRaisesRegex(ValueError, "Unknown agent capability"):
            parse_agent_capabilities(["code.modfy"])

    def test_config_rejects_unknown_duplicate_empty_and_invalid_priority(self):
        base = {
            "schema_version": 1,
            "default_agent": "a",
            "agents": {
                "a": {
                    "adapter": "virtuoso.agents.codex:CodexAdapter",
                    "executable": "codex",
                    "capabilities": ["code.modify"],
                }
            },
        }
        for capabilities, priority, pattern in (
            (["code.modfy"], 50, "Unknown agent capability"),
            (["code.modify", "code.modify"], 50, "Duplicate agent capability"),
            ([], 50, "must not be empty"),
            (["code.modify"], 101, "priority"),
        ):
            payload = json.loads(json.dumps(base))
            payload["agents"]["a"]["capabilities"] = capabilities
            payload["agents"]["a"]["priority"] = priority
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "agents.json"
                path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaisesRegex(AgentConfigError, pattern):
                    AgentRegistry.from_file(path)

    def test_required_preferred_priority_and_tie_are_deterministic(self):
        a = definition("a", ["code.modify"], priority=90)
        b = definition("b", ["code.modify", "test.write"], priority=40)
        registry = registry_with(
            (a, DynamicAdapter("a", [])),
            (b, DynamicAdapter("b", [])),
        )
        router = AgentRouter(registry)
        self.assertEqual(
            router.route(self.request(["code.modify", "test.write"]), attempt=1).selected_agent,
            "b",
        )
        self.assertEqual(
            router.route(self.request(["code.modify"], ["test.write"]), attempt=1).selected_agent,
            "b",
        )
        self.assertEqual(
            router.route(self.request(["code.modify"]), attempt=1).selected_agent,
            "a",
        )
        equal_a = definition("alpha", ["code.modify"], priority=50)
        equal_b = definition("beta", ["code.modify"], priority=50)
        tied = AgentRouter(
            registry_with(
                (equal_b, DynamicAdapter("beta", [])),
                (equal_a, DynamicAdapter("alpha", [])),
            )
        )
        self.assertEqual(
            {tied.route(self.request(["code.modify"]), attempt=1).selected_agent for _ in range(100)},
            {"alpha"},
        )

    def test_disabled_unavailable_excluded_and_explicit_capability_safety(self):
        unavailable = definition("a", ["code.modify"], priority=100)
        disabled = definition("b", ["code.modify"], priority=90, enabled=False)
        available = definition("c", ["code.modify"], priority=20)
        registry = registry_with(
            (unavailable, DynamicAdapter("a", [], available=False)),
            (disabled, DynamicAdapter("b", [])),
            (available, DynamicAdapter("c", [])),
        )
        router = AgentRouter(registry)
        self.assertEqual(router.route(self.request(["code.modify"]), attempt=1).selected_agent, "c")
        self.assertIsNone(
            router.route(self.request(["code.modify"], excluded=("c",)), attempt=1).selected_agent
        )
        explicit = router.route(self.request(["test.write"], requested="c"), attempt=1)
        self.assertIsNone(explicit.selected_agent)
        self.assertEqual(
            explicit.reason,
            "requested agent c does not satisfy required capabilities: test.write",
        )
        self.assertIsNone(
            router.route(self.request(["code.modify"], requested="a"), attempt=1).selected_agent
        )

    def test_no_eligible_blocks_before_workspace_and_audits_bounded_reason(self):
        selected = definition("only", ["code.modify"])
        registry = registry_with((selected, DynamicAdapter("only", [])))

        class NoWorkspace:
            def create_workspace(self, *args, **kwargs):
                raise AssertionError("routing failure must not create workspace")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = CoordinationService(
                repository_root=root,
                projects_root=root / "projects",
                agent_registry=registry,
                workspace_mode="worktree",
                workspace_manager=NoWorkspace(),
            )
            submission = service.submit_task(
                "work",
                project_name="demo",
                agent="auto",
                required_capabilities=["test.write"],
            )
            outcome = service.execute_task("demo", submission.task_id)
            self.assertEqual(outcome.result.error_type, "no_eligible_agent")
            details = service.get_task("demo", submission.task_id)
            self.assertEqual(details.state.status, TaskStatus.BLOCKED)
            self.assertEqual(len(details.routings), 1)
            project = ProjectStore.from_name(service.projects_root, "demo")
            events = read_audit_log(project.log_path, project="demo")
            routed = [item for item in events if item["event"] == "routing.failed"]
            self.assertEqual(len(routed), 1)
            self.assertNotIn("work", routed[0]["payload"])

    def test_pilot_mutation_routing_uses_only_claude_or_codex(self):
        registry = self.pilot_registry()
        definitions = {
            item.key: item for item in registry.definitions(enabled_only=False)
        }
        claude = DynamicAdapter("claude-code", [])
        codex = DynamicAdapter("codex", [])
        antigravity = NeverStartedAdapter("antigravity")
        registry.register_instance(definitions["claude-code"], claude)
        registry.register_instance(definitions["codex"], codex)
        registry.register_instance(definitions["antigravity"], antigravity)
        router = AgentRouter(registry)
        mutation = self.request(["code.modify", "test.write"])

        selected = router.route(mutation, attempt=1)
        claude.available = False
        fallback_selection = router.route(mutation, attempt=2)

        self.assertEqual(selected.selected_agent, "claude-code")
        self.assertEqual(fallback_selection.selected_agent, "codex")
        self.assertNotIn(
            "antigravity",
            {selected.selected_agent, fallback_selection.selected_agent},
        )
        self.assertEqual(antigravity.detect_calls, 0)
        self.assertEqual(antigravity.execute_calls, 0)

    def test_explicit_pilot_antigravity_mutation_fails_before_workspace_or_process(
        self,
    ):
        registry = self.pilot_registry()
        definitions = {
            item.key: item for item in registry.definitions(enabled_only=False)
        }
        antigravity = NeverStartedAdapter("antigravity")
        registry.register_instance(definitions["antigravity"], antigravity)

        class NoWorkspace:
            def create_workspace(self, *args, **kwargs):
                raise AssertionError("rejected submission must not create a workspace")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = CoordinationService(
                repository_root=root,
                projects_root=root / "projects",
                agent_registry=registry,
                workspace_mode="worktree",
                workspace_manager=NoWorkspace(),
            )
            for capability in ("code.modify", "test.write"):
                with self.subTest(capability=capability):
                    decision = AgentRouter(registry).route(
                        self.request([capability], requested="antigravity"),
                        attempt=1,
                    )
                    self.assertIsNone(decision.selected_agent)
                    self.assertEqual(
                        decision.reason,
                        "requested agent antigravity does not satisfy required "
                        f"capabilities: {capability}",
                    )
                    with self.assertRaisesRegex(KeyError, "Agent is disabled"):
                        service.submit_task(
                            "mutation",
                            project_name="demo",
                            agent="antigravity",
                            required_capabilities=[capability],
                        )
            self.assertFalse((root / "projects" / "demo").exists())
        self.assertEqual(antigravity.detect_calls, 0)
        self.assertEqual(antigravity.execute_calls, 0)

    def test_pilot_claude_quota_falls_back_to_codex_not_antigravity(self):
        registry = self.pilot_registry()
        definitions = {
            item.key: item for item in registry.definitions(enabled_only=False)
        }
        claude = DynamicAdapter(
            "claude-code",
            [ExecutionResult(False, "claude-code", 1, error_type="quota")],
        )
        codex = DynamicAdapter(
            "codex", [ExecutionResult(True, "codex", 0, stdout="done")]
        )
        antigravity = NeverStartedAdapter("antigravity")
        registry.register_instance(definitions["claude-code"], claude)
        registry.register_instance(definitions["codex"], codex)
        registry.register_instance(definitions["antigravity"], antigravity)

        with tempfile.TemporaryDirectory() as directory:
            project = ProjectStore.from_name(Path(directory), "demo")
            tasks = TaskStore(project)
            task = tasks.create_task("work", agent="claude-code")
            outcome = Orchestrator(registry).execute_task(
                tasks,
                task.state.id,
                "claude-code",
                required_capabilities=["code.modify", "test.write"],
            )

        self.assertTrue(outcome.success)
        self.assertEqual(outcome.completed_by, "codex")
        self.assertEqual(
            [item.agent for item in outcome.attempts], ["claude-code", "codex"]
        )
        self.assertEqual(antigravity.detect_calls, 0)
        self.assertEqual(antigravity.execute_calls, 0)

    def test_auto_retry_reroutes_and_preserves_history(self):
        a = definition("a", ["code.modify"], priority=90)
        b = definition("b", ["code.modify"], priority=50)
        adapter_a = DynamicAdapter(
            "a", [ExecutionResult(False, "a", 2, stderr="failed", error_type="nonzero_exit")]
        )
        adapter_b = DynamicAdapter("b", [ExecutionResult(True, "b", 0, stdout="done")])
        registry = registry_with((a, adapter_a), (b, adapter_b))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = CoordinationService(
                repository_root=root,
                projects_root=root / "projects",
                agent_registry=registry,
            )
            submission = service.submit_task("work", project_name="demo", agent="auto")
            self.assertFalse(service.execute_task("demo", submission.task_id).success)
            adapter_a.available = False
            service.retry_task("demo", submission.task_id)
            self.assertTrue(service.execute_task("demo", submission.task_id).success)
            details = service.get_task("demo", submission.task_id)
            self.assertEqual([item.selected_agent for item in details.routings], ["a", "b"])
            self.assertEqual(details.state.requested_agent, "auto")

    def test_rework_preserves_auto_request_for_next_decision(self):
        with tempfile.TemporaryDirectory() as directory:
            project = ProjectStore.from_name(Path(directory), "demo")
            tasks = TaskStore(project)
            task = tasks.create_task("work", agent="auto", routing_mode="automatic")
            tasks.claim_for_execution(task.state.id)
            tasks.record_routing(
                task.state.id,
                routing_decision_id="routing_first",
                selected_agent="a",
                routing_mode="automatic",
            )
            tasks.mark_succeeded(task.state.id)
            reworked = tasks.requeue_for_review(task.state.id, "try again")
            self.assertEqual(reworked.state.requested_agent, "auto")
            self.assertEqual(reworked.state.routing_mode, "automatic")

    def test_fallback_skips_incompatible_agent(self):
        primary = definition(
            "primary", ["code.modify", "test.write"], fallback=["fallback"], fallback_on=["quota"]
        )
        fallback = definition("fallback", ["code.modify"])
        registry = registry_with(
            (primary, DynamicAdapter("primary", [ExecutionResult(False, "primary", 1, error_type="quota")])),
            (fallback, DynamicAdapter("fallback", [ExecutionResult(True, "fallback", 0)])),
        )
        with tempfile.TemporaryDirectory() as directory:
            project = ProjectStore.from_name(Path(directory), "demo")
            tasks = TaskStore(project)
            task = tasks.create_task("work", agent="primary")
            outcome = Orchestrator(registry).execute_task(
                tasks,
                task.state.id,
                "primary",
                required_capabilities=["test.write"],
            )
            self.assertFalse(outcome.success)
            self.assertEqual(len(outcome.attempts), 1)

    def test_agent_task_capability_does_not_grant_operator_authorization(self):
        self.assertIsNot(AgentTaskCapability.REVIEW_SUGGEST, Capability.REVIEW_SUGGEST)
        self.assertNotIn("publish.execute", {item.value for item in AgentTaskCapability})
        self.assertNotIn("cleanup.execute", {item.value for item in AgentTaskCapability})

    def test_legacy_cli_accepts_auto_and_explicit_requirements(self):
        from orchestrator import build_parser

        parsed = build_parser().parse_args(
            [
                "--agent",
                "auto",
                "--task",
                ".ai/tasks/task_1/task.md",
                "--require-capability",
                "code.modify",
                "--prefer-capability",
                "test.write",
            ]
        )
        self.assertEqual(parsed.agent, "auto")
        self.assertEqual(parsed.require_capability, ["code.modify"])

    def test_real_worktree_routing_smoke_preserves_validation_and_review(self):
        codex = definition("codex", ["code.modify", "test.write"], priority=50)
        claude = definition(
            "claude", ["code.modify", "architecture.analyze"], priority=60
        )
        registry = registry_with(
            (codex, RoutingWritingAdapter("codex")),
            (claude, RoutingWritingAdapter("claude")),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            projects = root / "projects"
            project = ProjectStore.from_name(projects, "demo")
            (project.project_path / ".gitignore").write_text(".ai/\n", encoding="utf-8")
            (project.project_path / "source.txt").write_text("base\n", encoding="utf-8")
            for arguments in (
                ("init",),
                ("config", "user.name", "Routing Test"),
                ("config", "user.email", "routing@example.invalid"),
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
            manager = GitWorktreeManager(projects, projects / ".virtuoso" / "worktrees")
            validation = ValidationPipeline(
                ValidationProfile(
                    "routing-smoke",
                    [
                        ValidationCheck(
                            "syntax",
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
                repository_root=root,
                projects_root=projects,
                agent_registry=registry,
                workspace_mode="worktree",
                workspace_manager=manager,
                validation_pipeline=validation,
            )
            first = service.submit_task(
                "write tests",
                project_name="demo",
                agent="auto",
                required_capabilities=["code.modify", "test.write"],
            )
            second = service.submit_task(
                "architecture change",
                project_name="demo",
                agent="auto",
                required_capabilities=["code.modify"],
                preferred_capabilities=["architecture.analyze"],
            )
            self.assertEqual(TaskSupervisor(service, max_parallel_tasks=2).run_once(), 2)
            first_detail = service.get_task("demo", first.task_id)
            second_detail = service.get_task("demo", second.task_id)
            self.assertEqual(first_detail.state.selected_agent, "codex")
            self.assertEqual(second_detail.state.selected_agent, "claude")
            self.assertNotEqual(
                first_detail.workspaces[-1].path, second_detail.workspaces[-1].path
            )
            self.assertEqual(first_detail.validations[-1].status.value, "passed")
            self.assertEqual(second_detail.validations[-1].status.value, "passed")
            self.assertEqual(first_detail.reviews[-1].status.value, "pending")
            self.assertEqual(second_detail.reviews[-1].status.value, "pending")
            self.assertEqual(len(RoutingStore(project).scan(first.task_id)[0]), 1)
            self.assertEqual(
                (project.project_path / "source.txt").read_text(encoding="utf-8"),
                "base\n",
            )


if __name__ == "__main__":
    unittest.main()
