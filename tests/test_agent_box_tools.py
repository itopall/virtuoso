"""Validation checks, plugin scripts and advisory CLIs run in the agent box
when it is required (virtuoso/boxed_runner.py); off leaves them as they were."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from env_guards import require_bwrap, require_slirp

from virtuoso.agent_box import AgentBoxPolicy, BoxAvailability, unboxed
from virtuoso.agent_home import AGENT_CREDENTIALS_MISSING
from virtuoso.agents.environment import AgentEnvironmentError, AgentEnvironmentPolicy
from virtuoso.boxed_runner import AGENT_BOX_UNAVAILABLE, BoxedProcessRunner
from virtuoso.core.models import Event, ExecutionResult, ValidationStatus, WorkspaceState
from virtuoso.core.validation import (
    SERVICE_PYTHON_PLACEHOLDER,
    ValidationCheck,
    ValidationPipeline,
    ValidationProfile,
)
from virtuoso.scripts.registry import ScriptManifest
from virtuoso.scripts.runner import ScriptRunner
from virtuoso.storage.project_store import ProjectStore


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

    def test_a_model_cli_without_a_login_is_refused_before_the_box(self):
        # #172: no codex auth.json at the persistent home and no configured
        # OPENAI_API_KEY (a keyring login cannot reach the box).
        base = Recording()
        runner = BoxedProcessRunner(self.layout.box(available=True), self.layout.environment(),
                                    workspace=None, base=base)
        with mock.patch.dict(os.environ, DAEMON, clear=True):
            result = runner.run(["/usr/bin/codex", "exec", "x"], actor="reviewer:x")
        self.assertEqual(result.error_type, AGENT_CREDENTIALS_MISSING)
        self.assertIn("Agent login missing", result.stderr)
        self.assertFalse(result.box_evidence.boxed)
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


def _make_symlinked_venv(base_dir: Path):
    """Create a desktop-style symlinked release venv:
    <base>/releases/abc123/venv/bin/python -> real python executable,
    with <base>/current -> <base>/releases/abc123 and a marker module in site-packages."""
    release_dir = base_dir / "releases" / "abc123"
    venv_dir = release_dir / "venv"
    bin_dir = venv_dir / "bin"
    site_packages = (
        venv_dir / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    )
    bin_dir.mkdir(parents=True)
    site_packages.mkdir(parents=True)
    real_python = Path(os.path.realpath(sys.executable))
    (venv_dir / "pyvenv.cfg").write_text(
        f"home = {real_python.parent}\ninclude-system-site-packages = false\n",
        encoding="utf-8",
    )
    (bin_dir / "python").symlink_to(real_python)
    (site_packages / "virtuoso_venv_marker.py").write_text(
        "MARKER = 'virtuoso-service-venv'\n",
        encoding="utf-8",
    )
    current_link = base_dir / "current"
    current_link.symlink_to(release_dir)
    return venv_dir, current_link / "venv", current_link / "venv" / "bin" / "python"


def _make_example_plugin(plugin_dir: Path, script_body: str) -> ScriptManifest:
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "run.py").write_text(script_body, encoding="utf-8")
    manifest_payload = {
        "name": "completion_message",
        "version": "1.0",
        "entrypoint": ["python3", "run.py"],
        "events": ["task.completed"],
        "timeout_seconds": 30,
        "failure_policy": "continue",
        "working_directory": "project",
        "idempotent": True,
    }
    manifest_path = plugin_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest_payload), encoding="utf-8")
    return ScriptManifest.from_file(manifest_path)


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

    @require_bwrap
    def test_validation_service_python_binds_canonical_venv_read_only(self):
        from virtuoso import boxed_runner
        from virtuoso.agents.registry import AgentDefinition, AgentRegistry
        from virtuoso.core.task_service import CoordinationService

        with tempfile.TemporaryDirectory() as tmp:
            layout = Layout(Path(tmp))
            venv_dir, symlink_prefix, symlink_python = _make_symlinked_venv(
                layout.host_home / ".local" / "share" / "virtuoso"
            )
            registry = AgentRegistry(
                [AgentDefinition("claude", "virtuoso.agents.claude:ClaudeAdapter", "C", True, "claude", 5)],
                default_agent="claude",
            )
            registry.use_box_policy(layout.box(available=True))
            registry.use_environment_policy(layout.environment())

            with mock.patch.object(sys, "executable", str(symlink_python)), \
                    mock.patch.object(sys, "prefix", str(symlink_prefix)), \
                    mock.patch.object(sys, "base_prefix", "/usr"):
                profile = ValidationProfile(
                    "default",
                    [ValidationCheck(
                        "python-unittest-discovery",
                        [SERVICE_PYTHON_PLACEHOLDER, "-m", "unittest", "discover"],
                        30.0,
                        True,
                        "task_workspace",
                        {},
                    )],
                )
                pipeline = ValidationPipeline(profile, mock.Mock())
                CoordinationService(
                    repository_root=layout.root,
                    projects_root=layout.projects,
                    agent_registry=registry,
                    validation_pipeline=pipeline,
                )

            expected_python = venv_dir / "bin" / "python"
            self.assertEqual(profile.checks[0].command[0], str(expected_python))
            self.assertNotEqual(
                profile.checks[0].command[0],
                os.path.realpath(str(symlink_python)),
            )

            specs = []
            real_launcher = boxed_runner.box_launcher

            def capture(spec):
                specs.append(spec)
                return real_launcher(spec)

            assert isinstance(pipeline.check_runner, BoxedProcessRunner)
            pipeline.check_runner.base = Recording()
            with mock.patch.object(boxed_runner, "box_launcher", side_effect=capture), \
                    mock.patch.dict(os.environ, DAEMON, clear=True):
                result = pipeline.check_runner.run(
                    profile.checks[0].command,
                    actor="validation:python-unittest-discovery",
                    cwd=layout.workspace,
                )
            self.assertTrue(result.success, result.stderr)
            self.assertEqual(len(specs), 1)
            spec = specs[0]
            self.assertIn(venv_dir, spec.read_only)
            self.assertNotIn(venv_dir, spec.writable)
            self.assertNotIn(layout.host_home, spec.read_only)
            self.assertNotIn(layout.projects, spec.read_only)
            self.assertNotIn(layout.projects, spec.openings)

    def test_validation_venv_inside_projects_root_is_not_bound(self):
        from virtuoso.agents.registry import AgentDefinition, AgentRegistry
        from virtuoso.core.task_service import CoordinationService

        with tempfile.TemporaryDirectory() as tmp:
            layout = Layout(Path(tmp))
            _, symlink_prefix, symlink_python = _make_symlinked_venv(
                layout.projects / "sneaky-venv"
            )
            registry = AgentRegistry(
                [AgentDefinition("claude", "virtuoso.agents.claude:ClaudeAdapter", "C", True, "claude", 5)],
                default_agent="claude",
            )
            registry.use_box_policy(layout.box(available=True))
            registry.use_environment_policy(layout.environment())
            pipeline = ValidationPipeline(mock.Mock(checks=()), mock.Mock())
            with mock.patch.object(sys, "executable", str(symlink_python)), \
                    mock.patch.object(sys, "prefix", str(symlink_prefix)), \
                    mock.patch.object(sys, "base_prefix", "/usr"):
                CoordinationService(
                    repository_root=layout.root,
                    projects_root=layout.projects,
                    agent_registry=registry,
                    validation_pipeline=pipeline,
                )
            assert isinstance(pipeline.check_runner, BoxedProcessRunner)
            self.assertEqual(pipeline.check_runner.extra_read_only, ())

    @require_bwrap
    def test_script_runner_binds_plugin_dir_read_only_in_box(self):
        from virtuoso import boxed_runner

        with tempfile.TemporaryDirectory() as tmp:
            layout = Layout(Path(tmp))
            plugin_dir = (
                layout.host_home
                / ".local"
                / "share"
                / "virtuoso"
                / "releases"
                / "abc123"
                / "app"
                / "scripts"
                / "plugins"
                / "example_plugin"
            )
            manifest = _make_example_plugin(plugin_dir, "print('ok')\n")
            specs = []
            real_launcher = boxed_runner.box_launcher

            def capture(spec):
                specs.append(spec)
                return real_launcher(spec)

            runner = ScriptRunner(
                BoxedProcessRunner(
                    layout.box(available=True),
                    layout.environment(),
                    writable=False,
                    base=Recording(),
                )
            )
            event = Event("task.completed", "2026-01-01T00:00:00+00:00", "demo")
            with mock.patch.object(boxed_runner, "box_launcher", side_effect=capture), \
                    mock.patch.dict(os.environ, DAEMON, clear=True):
                result = runner.run(
                    manifest,
                    event,
                    project_path=layout.project,
                    repository_path=layout.root,
                )
            self.assertTrue(result.success, result.stderr)
            self.assertEqual(len(specs), 1)
            spec = specs[0]
            resolved_plugin_dir = plugin_dir.resolve()
            self.assertIn(resolved_plugin_dir, spec.read_only)
            self.assertNotIn(resolved_plugin_dir, spec.writable)
            self.assertNotIn(layout.host_home, spec.read_only)
            self.assertNotIn(plugin_dir.parent.resolve(), spec.read_only)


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

    def test_validation_pipeline_runs_service_venv_python_in_box(self):
        from virtuoso.agents.registry import AgentDefinition, AgentRegistry
        from virtuoso.core.task_service import CoordinationService

        venv_dir, symlink_prefix, symlink_python = _make_symlinked_venv(
            self.layout.host_home / ".local" / "share" / "virtuoso"
        )
        project = ProjectStore.from_name(self.layout.projects, "demo")
        (self.layout.workspace / "test_box_venv.py").write_text(
            "import errno, os, sys, unittest\n"
            "import virtuoso_venv_marker\n\n"
            "class BoxVenvTest(unittest.TestCase):\n"
            "    def test_venv_semantics_and_isolation(self):\n"
            "        self.assertEqual(virtuoso_venv_marker.MARKER, 'virtuoso-service-venv')\n"
            f"        self.assertEqual(os.path.realpath(sys.prefix), {str(venv_dir)!r})\n"
            f"        with self.assertRaises(OSError) as ctx:\n"
            f"            open({str(venv_dir / 'write_probe')!r}, 'w').close()\n"
            "        self.assertEqual(ctx.exception.errno, errno.EROFS)\n"
            f"        self.assertFalse(os.path.exists({str(self.layout.host_home / '.ssh' / 'id')!r}))\n"
            f"        self.assertFalse(os.path.exists({str(self.layout.projects / 'other' / 'secret.txt')!r}))\n",
            encoding="utf-8",
        )
        workspace_manager = mock.Mock()
        workspace_manager.workspace_path.return_value = self.layout.workspace
        workspace_manager.fingerprint_workspace.return_value = "sha256:test"
        workspace = WorkspaceState(
            schema_version=1,
            workspace_id="ws_1",
            project="demo",
            task_id="task_1",
            attempt=1,
            repository=str(self.layout.project),
            path=str(self.layout.workspace),
            branch="virtuoso/task_1",
            base_revision="abc123",
            created_at="2026-01-01T00:00:00+00:00",
        )
        registry = AgentRegistry(
            [AgentDefinition("claude", "virtuoso.agents.claude:ClaudeAdapter", "C", True, "claude", 5)],
            default_agent="claude",
        )
        registry.use_box_policy(self.layout.box())
        registry.use_environment_policy(self.layout.environment())

        with mock.patch.object(sys, "executable", str(symlink_python)), \
                mock.patch.object(sys, "prefix", str(symlink_prefix)), \
                mock.patch.object(sys, "base_prefix", "/usr"):
            profile = ValidationProfile(
                "default",
                [ValidationCheck(
                    "python-unittest-discovery",
                    [SERVICE_PYTHON_PLACEHOLDER, "-m", "unittest", "discover"],
                    30.0,
                    True,
                    "task_workspace",
                    {},
                )],
            )
            pipeline = ValidationPipeline(profile, workspace_manager)
            CoordinationService(
                repository_root=self.layout.root,
                projects_root=self.layout.projects,
                agent_registry=registry,
                validation_pipeline=pipeline,
            )

        with mock.patch.dict(os.environ, DAEMON, clear=True):
            result = pipeline.run(project, workspace)

        self.assertEqual(
            result.status,
            ValidationStatus.PASSED,
            msg=result.checks[0].message if result.checks else result.summary,
        )

    def test_script_runner_executes_plugin_from_host_home_in_box(self):
        plugin_dir = (
            self.layout.host_home
            / ".local"
            / "share"
            / "virtuoso"
            / "releases"
            / "abc123"
            / "app"
            / "scripts"
            / "plugins"
            / "example_plugin"
        )
        script_body = (
            "import errno, json, os, sys\n"
            "event = json.loads(os.environ['VIRTUOSO_EVENT_JSON'])\n"
            "plugin_dir = os.path.dirname(os.path.abspath(__file__))\n"
            "try:\n"
            "    open(os.path.join(plugin_dir, 'write_probe'), 'w').close()\n"
            "    sys.exit(99)\n"
            "except OSError as exc:\n"
            "    assert exc.errno == errno.EROFS, exc\n"
            f"assert not os.path.exists({str(self.layout.host_home / '.ssh' / 'id')!r})\n"
            "print(f\"handled:{event['event_id']}:{event['project']}\")\n"
        )
        manifest = _make_example_plugin(plugin_dir, script_body)
        runner = ScriptRunner(
            BoxedProcessRunner(
                self.layout.box(),
                self.layout.environment(),
                writable=False,
            )
        )
        event = Event(
            "task.completed",
            "2026-01-01T00:00:00+00:00",
            "demo",
            event_id="event_boxed_plugin_52",
        )
        with mock.patch.dict(os.environ, DAEMON, clear=True):
            result = runner.run(
                manifest,
                event,
                project_path=self.layout.project,
                repository_path=self.layout.root,
            )
        self.assertTrue(result.success, f"error_type={result.error_type} stderr={result.stderr}")
        self.assertEqual(result.stdout.strip(), "handled:event_boxed_plugin_52:demo")


class BoxedRunnerEvidenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.layout = Layout(Path(directory.name))

    def test_boxed_runner_records_evidence_for_off_required_refused_and_oserror(self):
        import virtuoso.boxed_runner as boxed_runner_mod
        from virtuoso.process import ProcessRunner

        off_runner = BoxedProcessRunner(unboxed(), self.layout.environment(), base=Recording())
        off_res = off_runner.run(["make"], actor="validation:x", cwd=self.layout.workspace)
        self.assertIsNotNone(off_res.box_evidence)
        self.assertEqual(off_res.box_evidence.to_dict(), {
            "schema_version": 1,
            "box_mode": "off",
            "boxed": False,
            "box_runtime": None,
            "box_network": None,
            "run_home_isolated": False,
            "codex_boxed_network": None,
        })

        refused_runner = BoxedProcessRunner(self.layout.box(available=False), self.layout.environment(), base=Recording())
        with mock.patch.dict(os.environ, DAEMON, clear=True):
            refused_res = refused_runner.run(["make"], actor="validation:x", cwd=self.layout.workspace)
        self.assertEqual(refused_res.error_type, AGENT_BOX_UNAVAILABLE)
        self.assertIsNotNone(refused_res.box_evidence)
        self.assertEqual(refused_res.box_evidence.to_dict(), {
            "schema_version": 1,
            "box_mode": "required",
            "boxed": False,
            "box_runtime": None,
            "box_network": None,
            "run_home_isolated": False,
            "codex_boxed_network": None,
        })

        req_runner = BoxedProcessRunner(self.layout.box(available=True), self.layout.environment(), base=Recording())
        with mock.patch.dict(os.environ, DAEMON, clear=True), mock.patch("shutil.which", return_value="/usr/bin/bwrap"):
            req_res = req_runner.run(["make"], actor="validation:x", cwd=self.layout.workspace)
        self.assertIsNotNone(req_res.box_evidence)
        self.assertEqual(req_res.box_evidence.to_dict(), {
            "schema_version": 1,
            "box_mode": "required",
            "boxed": True,
            "box_runtime": "bwrap",
            "box_network": "slirp",
            "run_home_isolated": False,
            "codex_boxed_network": None,
        })

        def failing_launcher(spec):
            def _launch(argv, **popen_options):
                raise FileNotFoundError("bwrap vanished")
            return _launch

        oserr_runner = BoxedProcessRunner(self.layout.box(available=True), self.layout.environment(), base=ProcessRunner())
        with (
            mock.patch.dict(os.environ, DAEMON, clear=True),
            mock.patch("shutil.which", return_value="/usr/bin/bwrap"),
            mock.patch.object(boxed_runner_mod, "box_launcher", side_effect=failing_launcher),
        ):
            oserr_res = oserr_runner.run(["make"], actor="validation:x", cwd=self.layout.workspace)
        self.assertEqual(oserr_res.error_type, "unavailable")
        self.assertIsNotNone(oserr_res.box_evidence)
        self.assertTrue(oserr_res.box_evidence.boxed)
        self.assertEqual(oserr_res.box_evidence.box_runtime, "bwrap")

    def test_validation_pipeline_persists_check_box_evidence(self):
        from virtuoso.storage.validation_store import ValidationStore

        project = ProjectStore(self.layout.project, allowed_root=self.layout.projects)
        workspace = WorkspaceState(
            schema_version=1,
            workspace_id="ws_ev",
            project="demo",
            task_id="task_ev",
            attempt=1,
            repository=str(self.layout.project),
            path=str(self.layout.workspace),
            branch="virtuoso/task_ev/attempt-1",
            base_revision="0" * 40,
            created_at="2026-01-01T00:00:00+00:00",
        )
        manager = mock.Mock()
        manager.workspace_path.return_value = self.layout.workspace
        manager.fingerprint_workspace.return_value = "sha256:ev"
        profile = ValidationProfile(
            "default",
            [ValidationCheck("unit", ["true"], 10.0, True, "task_workspace", {})],
        )
        check_runner = BoxedProcessRunner(self.layout.box(available=True), self.layout.environment(), base=Recording())
        pipeline = ValidationPipeline(profile, manager, check_runner=check_runner)
        with mock.patch.dict(os.environ, DAEMON, clear=True), mock.patch("shutil.which", return_value="/usr/bin/bwrap"):
            result = pipeline.run(project, workspace)
        persisted = ValidationStore(project).get("task_ev", result.validation_id)
        self.assertEqual(persisted.checks[0].box_evidence, {
            "schema_version": 1,
            "box_mode": "required",
            "boxed": True,
            "box_runtime": "bwrap",
            "box_network": "slirp",
            "run_home_isolated": False,
            "codex_boxed_network": None,
        })


if __name__ == "__main__":
    unittest.main()
