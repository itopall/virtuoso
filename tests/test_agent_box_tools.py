"""Validation checks, plugin scripts and advisory CLIs run in the agent box
when it is required (virtuoso/boxed_runner.py); off leaves them as they were."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from env_guards import require_bwrap, require_slirp

from virtuoso.agent_box import AgentBoxPolicy, BoxAvailability, unboxed
from virtuoso.agents.environment import AgentEnvironmentError, AgentEnvironmentPolicy
from virtuoso.boxed_runner import AGENT_BOX_UNAVAILABLE, BoxedProcessRunner
from virtuoso.core.models import ExecutionResult


class Recording:
    def __init__(self):
        self.calls = []

    def run(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        return ExecutionResult(True, kwargs.get("actor", "x"), 0)


class DummyAdvisoryAdapter:
    def __init__(self, definition, process_runner=None):
        self.definition = definition
        self.process_runner = process_runner


class Layout:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.host_home = self.root / "host-home"
        (self.host_home / ".ssh").mkdir(parents=True)
        (self.host_home / ".ssh" / "id").write_text("HOST-SECRET")
        self.projects = self.root / "projects"
        self.workspace = self.projects / ".virtuoso" / "worktrees" / "demo" / "task"
        self.workspace.mkdir(parents=True)
        self.project = self.projects / "demo"
        self.project.mkdir()
        (self.projects / "other").mkdir()
        (self.projects / "other" / "secret.txt").write_text("OTHER-PROJECT")
        self.daemon_home = self.root / "daemon-home"
        (self.daemon_home / ".claude").mkdir(parents=True)
        (self.daemon_home / ".claude" / ".credentials.json").write_text('{"login": 1}')

    def box(self, mode="required", available=None):
        options = {}
        if available is not None:
            options["probe"] = lambda network: BoxAvailability(available, "" if available else "no userns")
        return AgentBoxPolicy(mode, projects_root=self.projects,
                              control_socket=Path("/run/virtuoso/control.sock"),
                              host_home=self.host_home, **options)

    def environment(self, **changes):
        values = dict(path="/usr/bin:/bin", home=str(self.daemon_home),
                      credentials=(("claude", ("ANTHROPIC_API_KEY",)),),
                      run_homes_root=str(self.projects / ".virtuoso" / "agent-homes"))
        values.update(changes)
        return AgentEnvironmentPolicy(**values)


DAEMON = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8",
          "ANTHROPIC_API_KEY": "sk-ant", "DAEMON_SECRET": "daemon-only", "OPENAI_API_KEY": "sk-oa"}


class BoxedRunnerUnitTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.layout = Layout(Path(directory.name))

    def test_off_is_the_plain_runner(self):
        base = Recording()
        runner = BoxedProcessRunner(unboxed(), self.layout.environment(), base=base)
        runner.run(["make", "test"], actor="validation:x", cwd=self.layout.workspace,
                   environment={"A": "1"}, timeout_seconds=5)
        self.assertEqual(base.calls, [(["make", "test"], {
            "actor": "validation:x", "cwd": self.layout.workspace, "environment": {"A": "1"},
            "inherit_environment": True, "timeout_seconds": 5,
        })])

    def test_required_but_unavailable_runs_nothing(self):
        base = Recording()
        runner = BoxedProcessRunner(self.layout.box(available=False), self.layout.environment(), base=base)
        result = runner.run(["make"], actor="validation:x", cwd=self.layout.workspace)
        self.assertEqual(result.error_type, AGENT_BOX_UNAVAILABLE)
        self.assertIn("no userns", result.stderr)
        self.assertEqual(base.calls, [])

    def test_legacy_environment_mode_is_refused(self):
        base = Recording()
        runner = BoxedProcessRunner(self.layout.box(available=True),
                                    AgentEnvironmentPolicy(mode="insecure-legacy-inherit"), base=base)
        result = runner.run(["make"], actor="x", cwd=self.layout.workspace)
        self.assertEqual(result.error_type, AGENT_BOX_UNAVAILABLE)
        self.assertEqual(base.calls, [])

    def test_workspace_argument_validation(self):
        with self.assertRaises(ValueError):
            BoxedProcessRunner(unboxed(), self.layout.environment(), workspace="invalid")

    def test_agent_environment_error_refuses(self):
        base = Recording()
        env_policy = mock.Mock()
        env_policy.build_for_agent.side_effect = AgentEnvironmentError("missing key")
        runner = BoxedProcessRunner(self.layout.box(available=True), env_policy, base=base)
        result = runner.run(["make"], actor="x", cwd=self.layout.workspace)
        self.assertEqual(result.error_type, AGENT_BOX_UNAVAILABLE)
        self.assertIn("missing key", result.stderr)
        self.assertEqual(base.calls, [])

    def test_box_policy_swapped_to_unboxed(self):
        base = Recording()
        box_policy = mock.Mock(required=True, box_for=mock.Mock(return_value=None))
        runner = BoxedProcessRunner(box_policy, self.layout.environment(), base=base)
        result = runner.run(["make"], actor="x", cwd=self.layout.workspace)
        self.assertEqual(result.error_type, AGENT_BOX_UNAVAILABLE)
        self.assertEqual(base.calls, [])

    @require_bwrap
    def test_a_model_cli_gets_its_credentials_and_a_run_home(self):
        base = Recording()
        runner = BoxedProcessRunner(self.layout.box(available=True), self.layout.environment(),
                                    workspace=None, base=base)
        with mock.patch.dict(os.environ, DAEMON, clear=True):
            runner.run(["/usr/bin/claude", "-p", "x"], actor="reviewer:x")
        _, kwargs = base.calls[0]
        environment = kwargs["environment"]
        self.assertEqual(environment["ANTHROPIC_API_KEY"], "sk-ant")
        self.assertNotIn("OPENAI_API_KEY", environment)
        self.assertNotIn("DAEMON_SECRET", environment)
        self.assertIn("/agent-homes/runs/claude-", environment["HOME"])
        self.assertFalse(kwargs["inherit_environment"])
        self.assertIn("launcher", kwargs)

    @require_bwrap
    def test_a_plain_command_gets_no_credentials(self):
        base = Recording()
        runner = BoxedProcessRunner(self.layout.box(available=True), self.layout.environment(),
                                    writable=True, base=base)
        with mock.patch.dict(os.environ, DAEMON, clear=True):
            runner.run(["make", "test"], actor="validation:x", cwd=self.layout.workspace,
                       environment={"CI": "1"})
        environment = base.calls[0][1]["environment"]
        self.assertNotIn("ANTHROPIC_API_KEY", environment)
        self.assertEqual(environment["CI"], "1")
        self.assertEqual(environment["HOME"], "/tmp/home")

    @require_bwrap
    def test_writable_predicate(self):
        specs = []
        from virtuoso import boxed_runner

        real = boxed_runner.box_launcher

        def recording(spec):
            specs.append(spec)
            return real(spec)

        runner = BoxedProcessRunner(
            self.layout.box(available=True), self.layout.environment(),
            writable=lambda path: path == self.layout.workspace, base=Recording(),
        )
        with mock.patch.object(boxed_runner, "box_launcher", side_effect=recording), \
                mock.patch.dict(os.environ, DAEMON, clear=True):
            runner.run(["x"], actor="script:a", cwd=self.layout.workspace)
            runner.run(["x"], actor="script:a", cwd=self.layout.project)
        self.assertEqual(specs[0].writable, (self.layout.workspace,))
        self.assertEqual(specs[1].writable, ())


class WiringTests(unittest.TestCase):
    def test_validation_checks_use_the_check_runner(self):
        from virtuoso.core.validation import ValidationPipeline

        pipeline = ValidationPipeline(mock.Mock(checks=()), mock.Mock(), Recording(), check_runner=Recording())
        self.assertIsNotNone(pipeline.check_runner)
        source = Path(__file__).resolve().parents[1] / "virtuoso" / "core" / "validation.py"
        self.assertIn("(self.check_runner or self.process_runner).run(", source.read_text())

    def test_coordination_service_boxes_checks_scripts_and_advisory_clis(self):
        from virtuoso.agents.registry import AgentDefinition, AgentRegistry
        from virtuoso.core.task_service import CoordinationService
        from virtuoso.core.validation import ValidationPipeline

        with tempfile.TemporaryDirectory() as tmp:
            layout = Layout(Path(tmp))
            registry = AgentRegistry(
                [AgentDefinition("claude", "virtuoso.agents.claude:ClaudeAdapter", "C", True, "claude", 5)],
                default_agent="claude",
            )
            registry.use_box_policy(layout.box())
            pipeline = ValidationPipeline(mock.Mock(checks=()), mock.Mock())
            service = CoordinationService(
                repository_root=layout.root, projects_root=layout.projects,
                agent_registry=registry, validation_pipeline=pipeline,
            )
            self.assertIsInstance(pipeline.check_runner, BoxedProcessRunner)
            self.assertTrue(pipeline.check_runner.writable)
            self.assertIsInstance(service.script_runner.process_runner, BoxedProcessRunner)
            for advisory in (service.analyzer_registry, service.reviewer_registry,
                             service.planner_registry, service.critic_registry):
                runner = advisory._process_runner
                self.assertIsInstance(runner, BoxedProcessRunner)
                self.assertFalse(runner.writable)
            self.assertEqual(service.critic_registry._process_runner.workspace, "cwd")
            self.assertIsNone(service.reviewer_registry._process_runner.workspace)

    def test_is_task_workspace(self):
        from virtuoso.core.task_service import CoordinationService

        with tempfile.TemporaryDirectory() as tmp:
            layout = Layout(Path(tmp))
            service = CoordinationService(
                repository_root=layout.root, projects_root=layout.projects,
                agent_registry=mock.Mock(),
            )
            service.workspace_manager = mock.Mock(worktree_root=layout.projects / ".virtuoso" / "worktrees")
            worktree_path = service.workspace_manager.worktree_root / "demo" / "task"
            self.assertTrue(service._is_task_workspace(worktree_path))
            self.assertFalse(service._is_task_workspace(layout.project))
            service.workspace_manager = None
            self.assertFalse(service._is_task_workspace(worktree_path))

    def test_construct_with_runner(self):
        from virtuoso.process import construct_with_runner

        dummy_runner = Recording()

        class AdapterWithRunner:
            def __init__(self, definition, process_runner=None):
                self.definition = definition
                self.runner = process_runner

        class AdapterWithoutRunner:
            def __init__(self, definition):
                self.definition = definition

        obj1 = construct_with_runner(AdapterWithRunner, "def1", dummy_runner)
        self.assertIs(obj1.runner, dummy_runner)

        obj2 = construct_with_runner(AdapterWithoutRunner, "def2", dummy_runner)
        self.assertEqual(obj2.definition, "def2")

        obj3 = construct_with_runner(AdapterWithRunner, "def3", None)
        self.assertIsNone(obj3.runner)

        def bad_adapter(defn):
            return defn

        with mock.patch("inspect.signature", side_effect=TypeError):
            obj4 = construct_with_runner(bad_adapter, "def4", dummy_runner)
            self.assertEqual(obj4, "def4")

    def test_advisory_registries_construct_with_runner(self):
        from virtuoso.analyzers.registry import AnalyzerDefinition, AnalyzerRegistry
        from virtuoso.critics.registry import CriticDefinition, CriticRegistry
        from virtuoso.planners.registry import PlannerDefinition, PlannerRegistry
        from virtuoso.reviewers.registry import ReviewerDefinition, ReviewerRegistry

        runner = Recording()

        ar = AnalyzerRegistry([AnalyzerDefinition("a", "virtuoso.analyzers.cli:ConfiguredCliRequirementAnalyzer", True, "echo", ("{prompt}",), 5, "1.0")], default_analyzer="a")
        ar.use_process_runner(runner)
        self.assertIs(ar.get("a").process_runner, runner)

        cr = CriticRegistry([CriticDefinition("c", "virtuoso.critics.antigravity:AntigravityPlanCritic", True, "echo", 5, "1.0", ("plan.review",))], default_critic="c")
        cr.use_process_runner(runner)
        self.assertIs(cr.get("c").process_runner, runner)

        pr = PlannerRegistry([PlannerDefinition("p", "virtuoso.planners.cli:ConfiguredCliAdvisoryPlanner", True, "echo", ("{prompt}",), 5, "1.0")], default_planner="p")
        pr.use_process_runner(runner)
        self.assertIs(pr.get("p").process_runner, runner)

        rr = ReviewerRegistry([ReviewerDefinition("r", "claude", "virtuoso.reviewers.cli:ConfiguredCliAdvisoryReviewer", True, "echo", ("{prompt}",), 5, "1.0")], default_reviewer="r")
        rr.use_process_runner(runner)
        self.assertIs(rr.get("r").process_runner, runner)


@require_slirp
class RealBoxedCommandTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.layout = Layout(Path(directory.name))

    def run_script(self, runner, script, **kwargs):
        with mock.patch.dict(os.environ, DAEMON, clear=True):
            return runner.run(["/bin/sh", "-c", script], actor="t", timeout_seconds=60, **kwargs)

    def test_a_validation_check_works_in_its_workspace_only(self):
        runner = BoxedProcessRunner(self.layout.box(), self.layout.environment(), writable=True)
        result = self.run_script(runner, (
            "echo built > out.txt; "
            f"cat {self.layout.host_home}/.ssh/id 2>/dev/null; "
            f"cat {self.layout.projects}/other/secret.txt 2>/dev/null; "
            "echo ENV=$DAEMON_SECRET$ANTHROPIC_API_KEY; echo CI=$CI"
        ), cwd=self.layout.workspace, environment={"CI": "1"})
        self.assertTrue(result.success, result.stderr)
        self.assertEqual((self.layout.workspace / "out.txt").read_text(), "built\n")
        for secret in ("HOST-SECRET", "OTHER-PROJECT", "daemon-only", "sk-ant"):
            self.assertNotIn(secret, result.stdout)
        self.assertIn("CI=1", result.stdout)

    def test_an_advisory_cli_has_no_workspace(self):
        runner = BoxedProcessRunner(self.layout.box(), self.layout.environment(), workspace=None)
        result = self.run_script(runner, (
            f"ls {self.layout.projects} 2>&1 | head -1; "
            f"ls {self.layout.workspace} 2>/dev/null && echo SAW-WORKSPACE; pwd"
        ))
        self.assertTrue(result.success, result.stderr)
        self.assertNotIn("SAW-WORKSPACE", result.stdout)
        self.assertIn("/tmp/home", result.stdout)
        self.assertNotIn("demo", result.stdout)


if __name__ == "__main__":
    unittest.main()
