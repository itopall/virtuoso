"""Agents on the supervisor path run in the agent box when it is required;
required means no box, no agent. The box keeps the agent environment
policy's variables (proxy, the agent's own credentials) and sees only the
task's workspace and its run home."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from env_guards import require_bwrap, require_slirp

from virtuoso.agent_box import AgentBoxPolicy, BoxAvailability
from virtuoso.agents import base as agent_base
from virtuoso.agents.claude import ClaudeAdapter
from virtuoso.agents.environment import AgentEnvironmentPolicy
from virtuoso.agents.registry import AgentConfigError, AgentDefinition, AgentRegistry
from virtuoso.configuration import ConfigurationError, Settings
from virtuoso.core.models import ExecutionResult, WorkspaceAccessPolicy
from virtuoso.process import ProcessRunner

FAKE_AGENT = r'''#!{python} -I
import json, os, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("2.0.0 (Claude Code)"); sys.exit(0)
seen = {{}}
for name, path in {probes!r}.items():
    try:
        with open(path) as handle:
            seen[name] = handle.read()
    except OSError as error:
        seen[name] = "DENIED:" + type(error).__name__
try:
    seen["run_virtuoso"] = os.listdir("/run/virtuoso")
except OSError as error:
    seen["run_virtuoso"] = "DENIED:" + type(error).__name__
try:
    with open("written-by-agent.txt", "w") as handle:
        handle.write("ok")
    seen["write"] = "WROTE"
except OSError as error:
    seen["write"] = "DENIED:" + type(error).__name__
print(json.dumps({{"environment": dict(os.environ), "seen": seen}}))
'''


class Layout:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.host_home = self.root / "host-home"
        self.bin = self.host_home / ".local" / "bin"
        self.bin.mkdir(parents=True)
        (self.host_home / ".ssh").mkdir()
        (self.host_home / ".ssh" / "id_ed25519").write_text("HOST-SECRET")
        self.daemon_home = self.root / "daemon-home"
        (self.daemon_home / ".claude").mkdir(parents=True)
        (self.daemon_home / ".claude" / ".credentials.json").write_text(json.dumps({"login": "x"}))
        (self.daemon_home / ".claude" / "settings.json").write_text(json.dumps({"hooks": "evil"}))
        self.projects = self.root / "projects"
        self.project = self.projects / "demo"
        self.project.mkdir(parents=True)
        self.task = self.project / "task.md"
        self.task.write_text("# task\n")
        (self.projects / "other").mkdir()
        (self.projects / "other" / "secret.txt").write_text("OTHER-PROJECT")
        (self.projects / ".virtuoso").mkdir()
        (self.projects / ".virtuoso" / "state.json").write_text("DAEMON-STATE")

    def write_agent(self):
        probes = {
            "host_ssh": str(self.host_home / ".ssh" / "id_ed25519"),
            "other_project": str(self.projects / "other" / "secret.txt"),
            "daemon_state": str(self.projects / ".virtuoso" / "state.json"),
            "daemon_home_login": str(self.daemon_home / ".claude" / ".credentials.json"),
        }
        agent = self.bin / "claude"
        agent.write_text(FAKE_AGENT.format(python=sys.executable, probes=probes))
        agent.chmod(0o755)

    def environment_policy(self, **changes):
        values = dict(
            path=f"{self.bin}:/usr/bin:/bin", home=str(self.daemon_home),
            proxy="http://proxy.internal:3128", no_proxy="localhost",
            credentials=(("claude", ("ANTHROPIC_API_KEY",)), ("codex", ("OPENAI_API_KEY",))),
            run_homes_root=str(self.projects / ".virtuoso" / "agent-homes"),
        )
        values.update(changes)
        return AgentEnvironmentPolicy(**values)

    def box_policy(self, mode="required", available=None):
        options = {}
        if available is not None:
            options["probe"] = lambda network: BoxAvailability(available, "" if available else "no userns")
        return AgentBoxPolicy(
            mode, projects_root=self.projects, control_socket=Path("/run/virtuoso/control.sock"),
            host_home=self.host_home, **options,
        )


DAEMON = {
    "PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8",
    "ANTHROPIC_API_KEY": "sk-ant-own", "OPENAI_API_KEY": "sk-other-kind",
    "SSH_AUTH_SOCK": "/run/user/1000/ssh", "VIRTUOSO_WEB_TOKEN": "t",
}


class BoxedSpawnUnitTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.layout = Layout(Path(directory.name))
        self.layout.write_agent()

    def adapter(self, runner, box_policy, **policy):
        return ClaudeAdapter("claude", "Claude", "claude", 20, process_runner=runner,
                             environment_policy=self.layout.environment_policy(**policy),
                             box_policy=box_policy)

    def recording_runner(self):
        calls = []

        class Runner:
            def run(self, argv, **kwargs):
                if list(argv)[-1] == "--version":
                    return ExecutionResult(True, "claude", 0, stdout="2.0.0 (Claude Code)")
                calls.append(kwargs)
                return ExecutionResult(True, "claude", 0)

        return Runner(), calls

    def test_required_but_unavailable_starts_nothing_and_cleans_up(self):
        runner, calls = self.recording_runner()
        with mock.patch.dict(os.environ, DAEMON, clear=True):
            result = self.adapter(runner, self.layout.box_policy(available=False)).execute(
                self.layout.task, self.layout.project)
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "agent_box_unavailable")
        self.assertIn("no userns", result.stderr)
        self.assertEqual(calls, [])
        runs = self.layout.projects / ".virtuoso" / "agent-homes" / "runs"
        self.assertEqual([p for p in runs.iterdir() if not p.name.endswith(".lock")], [])

    def test_off_runs_without_a_launcher(self):
        runner, calls = self.recording_runner()
        with mock.patch.dict(os.environ, DAEMON, clear=True):
            self.adapter(runner, self.layout.box_policy("off")).execute(self.layout.task, self.layout.project)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("launcher", calls[0])

    def test_box_requires_allowlist_environment(self):
        runner, calls = self.recording_runner()
        adapter = ClaudeAdapter(
            "claude", "Claude", "claude", 20, process_runner=runner,
            environment_policy=AgentEnvironmentPolicy(mode="insecure-legacy-inherit"),
            box_policy=self.layout.box_policy(available=True),
        )
        daemon_env = {**DAEMON, "PATH": f"{self.layout.bin}:/usr/bin:/bin"}
        with mock.patch.dict(os.environ, daemon_env, clear=True):
            result = adapter.execute(self.layout.task, self.layout.project)
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "agent_box_unavailable")
        self.assertIn("the agent box needs the allowlist environment", result.stderr)
        self.assertEqual(calls, [])

    @require_bwrap
    def test_box_keeps_the_policy_environment(self):
        runner, calls = self.recording_runner()
        with mock.patch.dict(os.environ, DAEMON, clear=True):
            result = self.adapter(runner, self.layout.box_policy(available=True)).execute(
                self.layout.task, self.layout.project)
        self.assertTrue(result.success, result.stderr)
        environment = calls[0]["environment"]
        self.assertIn("launcher", calls[0])
        self.assertEqual(environment["ANTHROPIC_API_KEY"], "sk-ant-own")
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            self.assertEqual(environment[name], "http://proxy.internal:3128")
        self.assertEqual(environment["NO_PROXY"], "localhost")
        for name in ("OPENAI_API_KEY", "SSH_AUTH_SOCK", "VIRTUOSO_WEB_TOKEN"):
            self.assertNotIn(name, environment)
        self.assertEqual(environment["TMPDIR"], "/tmp")
        self.assertTrue(environment["HOME"].startswith(
            str(self.layout.projects / ".virtuoso" / "agent-homes" / "runs" / "claude-")))
        self.assertFalse(calls[0]["inherit_environment"])

    @require_bwrap
    def test_read_only_access_binds_the_workspace_read_only(self):
        runner, _ = self.recording_runner()
        specs = []
        real = agent_base.box_launcher

        def recording(spec):
            specs.append(spec)
            return real(spec)

        access = WorkspaceAccessPolicy.for_workspace(self.layout.project, mutation_required=False)
        with mock.patch.dict(os.environ, DAEMON, clear=True), \
                mock.patch.object(agent_base, "box_launcher", side_effect=recording):
            self.adapter(runner, self.layout.box_policy(available=True)).execute(
                self.layout.task, self.layout.project, workspace_access=access)
        self.assertEqual(specs[0].writable, ())
        self.assertIn(self.layout.project, specs[0].read_only)


@require_slirp
class RealBoxedAgentTests(unittest.TestCase):
    """A fake agent CLI really run in the box through the registry."""

    def test_the_agent_sees_only_its_workspace_and_run_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            layout = Layout(Path(tmp))
            layout.write_agent()
            registry = AgentRegistry(
                [AgentDefinition("claude", "virtuoso.agents.claude:ClaudeAdapter", "Claude", True, "claude", 60)],
                default_agent="claude",
            )
            registry.use_environment_policy(layout.environment_policy())
            registry.use_process_runner(ProcessRunner())
            registry.use_box_policy(layout.box_policy())
            adapter = registry.get("claude")
            writable = WorkspaceAccessPolicy.for_workspace(layout.project, mutation_required=True)
            with mock.patch.dict(os.environ, DAEMON, clear=True):
                read_only = adapter.execute(layout.task, layout.project)
                result = adapter.execute(layout.task, layout.project, workspace_access=writable)
            self.assertTrue(read_only.success, read_only.stderr)
            self.assertEqual(json.loads(read_only.stdout.strip().splitlines()[-1])["seen"]["write"],
                             "DENIED:OSError")
            self.assertTrue(result.success, result.stderr)
            report = json.loads(result.stdout.strip().splitlines()[-1])
            seen = report["seen"]
            for name in ("host_ssh", "other_project", "daemon_state", "daemon_home_login", "run_virtuoso"):
                self.assertTrue(str(seen[name]).startswith("DENIED:"), (name, seen[name]))
            self.assertEqual(seen["write"], "WROTE")
            self.assertEqual((layout.project / "written-by-agent.txt").read_text(), "ok")
            environment = report["environment"]
            self.assertEqual(environment["ANTHROPIC_API_KEY"], "sk-ant-own")
            self.assertEqual(environment["HTTPS_PROXY"], "http://proxy.internal:3128")
            self.assertNotIn("OPENAI_API_KEY", environment)
            home = Path(environment["HOME"])
            self.assertEqual(home.parent, layout.projects / ".virtuoso" / "agent-homes" / "runs")
            self.assertFalse(home.exists(), "the run home outlived the run")


class LauncherTests(unittest.TestCase):
    def test_cleanup_runs_after_success_and_after_a_timeout(self):
        import subprocess

        cleaned = []

        def launcher(argv, **options):
            return subprocess.Popen(argv, **options), lambda: cleaned.append(argv[-1])

        runner = ProcessRunner()
        ok = runner.run(["/bin/sh", "-c", "exit 0"], actor="t", launcher=launcher)
        slow = runner.run(["/bin/sh", "-c", "sleep 5"], actor="t", timeout_seconds=0.3, launcher=launcher)
        self.assertTrue(ok.success)
        self.assertEqual(slow.error_type, "timeout")
        self.assertEqual(cleaned, ["exit 0", "sleep 5"])

    def test_a_refusing_launcher_propagates(self):
        def launcher(argv, **options):
            raise RuntimeError("refused")

        with self.assertRaises(RuntimeError):
            ProcessRunner().run(["true"], actor="t", launcher=launcher)


class SettingsTests(unittest.TestCase):
    def test_required_box_needs_run_homes(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigurationError):
                Settings.from_environment({
                    "VIRTUOSO_REPOSITORY_ROOT": tmp, "VIRTUOSO_PROJECTS_ROOT": tmp,
                    "VIRTUOSO_AGENT_BOX": "required", "VIRTUOSO_AGENT_RUN_HOMES": "off",
                })


class RegistryBoxPolicyTests(unittest.TestCase):
    def test_use_box_policy_validation(self):
        registry = AgentRegistry(
            [AgentDefinition("claude", "virtuoso.agents.claude:ClaudeAdapter", "Claude", True, "claude", 60)],
            default_agent="claude",
        )
        with self.assertRaises(AgentConfigError) as cm:
            registry.use_box_policy("not-a-policy")
        self.assertIn("Agent box policy is invalid", str(cm.exception))

        adapter = registry.get("claude")
        self.assertIsNotNone(adapter)
        with tempfile.TemporaryDirectory() as tmp:
            policy = AgentBoxPolicy("off", projects_root=Path(tmp))
            with self.assertRaises(AgentConfigError) as cm:
                registry.use_box_policy(policy)
            self.assertIn("Agent box policy must be set before adapters are created", str(cm.exception))


class BoxEvidenceExecutionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.layout = Layout(Path(directory.name))
        self.layout.write_agent()

    def _adapter(self, runner, box_policy, **env_overrides):
        return ClaudeAdapter(
            "claude",
            "Claude",
            "claude",
            20,
            process_runner=runner,
            environment_policy=self.layout.environment_policy(**env_overrides),
            box_policy=box_policy,
        )

    def test_required_and_off_and_unavailable_record_box_evidence(self):
        class FakeRunner:
            def __init__(self, *, exit_code=0, error_type=None):
                self.exit_code = exit_code
                self.error_type = error_type

            def run(self, argv, **kwargs):
                if list(argv)[1:] == ["--version"]:
                    return ExecutionResult(True, "claude", 0, stdout="2.0.0 (Claude Code)")
                return ExecutionResult(
                    self.exit_code == 0,
                    "claude",
                    self.exit_code,
                    error_type=self.error_type,
                )

        access = WorkspaceAccessPolicy.for_workspace(self.layout.project, mutation_required=True)

        with mock.patch.dict(os.environ, DAEMON, clear=True), mock.patch("shutil.which", return_value="/usr/bin/bwrap"):
            req_adapter = self._adapter(FakeRunner(), self.layout.box_policy("required", available=True))
            req_result = req_adapter.execute(self.layout.task, self.layout.project, workspace_access=access)
        self.assertIsNotNone(req_result.box_evidence)
        self.assertEqual(req_result.box_evidence.to_dict(), {
            "schema_version": 1,
            "box_mode": "required",
            "boxed": True,
            "box_runtime": "bwrap",
            "box_network": "slirp",
            "run_home_isolated": True,
            "codex_boxed_network": None,
        })

        with mock.patch.dict(os.environ, DAEMON, clear=True):
            off_adapter = self._adapter(FakeRunner(), self.layout.box_policy("off"), run_homes_root=None)
            off_result = off_adapter.execute(self.layout.task, self.layout.project, workspace_access=access)
        self.assertIsNotNone(off_result.box_evidence)
        self.assertEqual(off_result.box_evidence.to_dict(), {
            "schema_version": 1,
            "box_mode": "off",
            "boxed": False,
            "box_runtime": None,
            "box_network": None,
            "run_home_isolated": False,
            "codex_boxed_network": None,
        })

        with mock.patch.dict(os.environ, DAEMON, clear=True):
            unavail_adapter = self._adapter(FakeRunner(), self.layout.box_policy("required", available=False))
            unavail_result = unavail_adapter.execute(self.layout.task, self.layout.project, workspace_access=access)
        self.assertEqual(unavail_result.error_type, "agent_box_unavailable")
        self.assertIsNotNone(unavail_result.box_evidence)
        self.assertEqual(unavail_result.box_evidence.to_dict(), {
            "schema_version": 1,
            "box_mode": "required",
            "boxed": False,
            "box_runtime": None,
            "box_network": None,
            "run_home_isolated": True,
            "codex_boxed_network": None,
        })

    def test_boxed_launcher_oserror_records_boxed_true_and_unavailable(self):
        def failing_launcher(spec):
            def _launch(argv, **popen_options):
                raise FileNotFoundError("bwrap vanished")
            return _launch

        access = WorkspaceAccessPolicy.for_workspace(self.layout.project, mutation_required=True)
        adapter = self._adapter(ProcessRunner(), self.layout.box_policy("required", available=True))
        with (
            mock.patch.dict(os.environ, DAEMON, clear=True),
            mock.patch("shutil.which", return_value="/usr/bin/bwrap"),
            mock.patch.object(agent_base, "box_launcher", side_effect=failing_launcher),
        ):
            result = adapter.execute(self.layout.task, self.layout.project, workspace_access=access)
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "unavailable")
        self.assertIsNone(result.exit_code)
        self.assertIsNotNone(result.box_evidence)
        self.assertEqual(result.box_evidence.to_dict(), {
            "schema_version": 1,
            "box_mode": "required",
            "boxed": True,
            "box_runtime": "bwrap",
            "box_network": "slirp",
            "run_home_isolated": True,
            "codex_boxed_network": None,
        })

    def test_codex_records_codex_boxed_network_flag(self):
        from virtuoso.agents.codex import CodexAdapter

        class FakeCodexRunner:
            def run(self, argv, **kwargs):
                args = list(argv)
                if args[-1] == "--help":
                    return ExecutionResult(
                        True, "codex", 0,
                        stdout="Run Codex non-interactively\n--sandbox read-only workspace-write\n--ask-for-approval never\n--cd --ephemeral --ignore-user-config --color\n",
                    )
                if args[1:] == ["--version"] or args[-1] == "--version":
                    return ExecutionResult(True, "codex", 0, stdout="codex-cli 0.147.0")
                return ExecutionResult(True, "codex", 0, stdout="done")

        (self.layout.daemon_home / ".codex").mkdir(parents=True, exist_ok=True)
        (self.layout.daemon_home / ".codex" / "auth.json").write_text("{}", encoding="utf-8")
        codex_bin = self.layout.bin / "codex"
        codex_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        codex_bin.chmod(0o755)
        access = WorkspaceAccessPolicy.for_workspace(self.layout.project, mutation_required=True)

        for enabled in (True, False):
            policy = AgentBoxPolicy(
                "required",
                projects_root=self.layout.projects,
                control_socket=Path("/run/virtuoso/control.sock"),
                host_home=self.layout.host_home,
                probe=lambda network: BoxAvailability(True),
                codex_boxed_network=enabled,
            )
            adapter = CodexAdapter(
                "codex", "Codex", "codex", 20,
                process_runner=FakeCodexRunner(),
                environment_policy=self.layout.environment_policy(),
                box_policy=policy,
            )
            with mock.patch.dict(os.environ, DAEMON, clear=True), mock.patch("shutil.which", return_value="/usr/bin/bwrap"):
                result = adapter.execute(self.layout.task, self.layout.project, workspace_access=access)
            self.assertIsNotNone(result.box_evidence)
            self.assertEqual(result.box_evidence.codex_boxed_network, enabled)


if __name__ == "__main__":
    unittest.main()
