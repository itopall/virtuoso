"""P0a/P0.2: agent processes get an allowlisted environment, not the daemon's."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fakes import ScriptAdapter
from virtuoso.agents.codex import CodexAdapter
from virtuoso.agents.environment import (
    AgentEnvironmentPolicy,
    EnvironmentControlledProcessRunner,
    agent_process_runner,
)
from virtuoso.agents.registry import (
    AgentConfigError,
    AgentDefinition,
    AgentRegistry,
    AgentRuntimeRequirement,
)
from virtuoso.configuration import ConfigurationError, Settings
from virtuoso.process import ProcessRunner

DUMP_ENV = "import json,os,sys; sys.stdout.write(json.dumps(dict(os.environ)))"

HOSTILE = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/home/daemon",
    "LANG": "C.UTF-8",
    "SSH_AUTH_SOCK": "/run/user/1000/ssh-agent",
    "DISPLAY": ":0",
    "XAUTHORITY": "/home/daemon/.Xauthority",
    "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
    "LD_PRELOAD": "/tmp/evil.so",
    "NODE_OPTIONS": "--require /tmp/evil.js",
    "PYTHONPATH": "/tmp/evil",
    "TELEGRAM_TOKEN": "secret-telegram",
    "VIRTUOSO_WEB_PRINCIPAL": "operator:pilot",
    "OPENAI_API_KEY": "sk-test-not-real",
}
MUST_NOT_REACH_AGENT = (
    "SSH_AUTH_SOCK", "DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS",
    "LD_PRELOAD", "NODE_OPTIONS", "PYTHONPATH", "TELEGRAM_TOKEN", "VIRTUOSO_WEB_PRINCIPAL",
)


def child_environment(runner):
    result = runner.run([sys.executable, "-I", "-c", DUMP_ENV], actor="test", timeout_seconds=10)
    assert result.success, result.stderr
    return json.loads(result.stdout)


class PolicyTests(unittest.TestCase):
    def test_allowlist_builds_only_named_variables(self):
        built = AgentEnvironmentPolicy("allowlist").build(HOSTILE)
        self.assertEqual(built, {"PATH": "/usr/bin:/bin", "HOME": "/home/daemon", "LANG": "C.UTF-8"})

    def test_passthrough_and_overrides(self):
        policy = AgentEnvironmentPolicy("allowlist", ("TZ",), path="/opt/agent/bin", home="/var/lib/agent")
        built = policy.build({**HOSTILE, "TZ": "UTC"})
        self.assertEqual(built["TZ"], "UTC")
        self.assertNotIn("OPENAI_API_KEY", built)
        self.assertEqual(built["PATH"], "/opt/agent/bin")
        self.assertEqual(built["HOME"], "/var/lib/agent")

    def test_denied_names_cannot_be_passed_through(self):
        for name in ("SSH_AUTH_SOCK", "LD_PRELOAD", "NODE_OPTIONS", "PYTHONPATH", "DBUS_SESSION_BUS_ADDRESS",
                     "VIRTUOSO_WEB_PRINCIPAL", "TELEGRAM_TOKEN", "DISPLAY",
                     # P0.2: credentials and proxies have their own mechanisms.
                     "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HTTPS_PROXY", "GH_TOKEN"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                AgentEnvironmentPolicy("allowlist", (name,))

    def test_bad_names_and_modes_are_rejected(self):
        with self.assertRaises(ValueError):
            AgentEnvironmentPolicy("allowlist", ("lower",))
        with self.assertRaises(ValueError):
            AgentEnvironmentPolicy("sometimes")

    def test_only_legacy_mode_keeps_default_runner(self):
        self.assertIsNone(agent_process_runner(AgentEnvironmentPolicy("insecure-legacy-inherit")))
        self.assertIsInstance(agent_process_runner(AgentEnvironmentPolicy()), EnvironmentControlledProcessRunner)


class ChildProcessTests(unittest.TestCase):
    def test_inherit_mode_still_inherits(self):
        with mock.patch.dict(os.environ, {"SSH_AUTH_SOCK": "/run/x"}):
            self.assertEqual(child_environment(ProcessRunner())["SSH_AUTH_SOCK"], "/run/x")

    def test_allowlist_child_sees_no_daemon_secrets(self):
        with mock.patch.dict(os.environ, HOSTILE, clear=True):
            env = child_environment(EnvironmentControlledProcessRunner(AgentEnvironmentPolicy("allowlist")))
        for name in MUST_NOT_REACH_AGENT:
            self.assertNotIn(name, env)
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertEqual(env["HOME"], "/home/daemon")

    def test_caller_cannot_reintroduce_inheritance_or_denied_names(self):
        runner = EnvironmentControlledProcessRunner(AgentEnvironmentPolicy("allowlist"), source=HOSTILE)
        with mock.patch.dict(os.environ, {"SSH_AUTH_SOCK": "/run/x"}):
            result = runner.run([sys.executable, "-I", "-c", DUMP_ENV], actor="t", inherit_environment=True)
        self.assertNotIn("SSH_AUTH_SOCK", json.loads(result.stdout))
        with self.assertRaises(ValueError):
            runner.run([sys.executable, "-c", "pass"], actor="t", environment={"LD_PRELOAD": "/x"})

    def test_adapter_execute_uses_controlled_environment(self):
        runner = EnvironmentControlledProcessRunner(AgentEnvironmentPolicy("allowlist"), source=HOSTILE)
        adapter = ScriptAdapter("dumper", DUMP_ENV)
        adapter.process_runner = runner
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp) / "task.md"
            task.write_text("# task\n")
            result = adapter.execute(task, Path(tmp))
        self.assertTrue(result.success, result.stderr)
        env = json.loads(result.stdout)
        for name in MUST_NOT_REACH_AGENT:
            self.assertNotIn(name, env)


class RegistryTests(unittest.TestCase):
    def registry(self, requirements=()):
        definition = AgentDefinition(
            "codex", "virtuoso.agents.codex:CodexAdapter", "Codex", True, "codex", 5,
            runtime_requirements=requirements,
        )
        return AgentRegistry([definition], default_agent="codex")

    def test_configured_adapters_receive_the_controlled_runner(self):
        registry = self.registry()
        runner = EnvironmentControlledProcessRunner(AgentEnvironmentPolicy("allowlist"))
        registry.use_process_runner(runner)
        adapter = registry.get("codex")
        self.assertIsInstance(adapter, CodexAdapter)
        self.assertIs(adapter.process_runner, runner)

    def test_runner_cannot_change_after_adapters_exist(self):
        registry = self.registry()
        registry.get("codex")
        with self.assertRaises(AgentConfigError):
            registry.use_process_runner(EnvironmentControlledProcessRunner(AgentEnvironmentPolicy("allowlist")))

    def test_runtime_probes_use_the_controlled_runner(self):
        script = "import os; print('leaked' if 'SSH_AUTH_SOCK' in os.environ else 'clean')"
        requirement = AgentRuntimeRequirement("python", Path(sys.executable).name, ("-I", "-c", script), None)
        registry = self.registry((requirement,))
        registry.use_process_runner(EnvironmentControlledProcessRunner(AgentEnvironmentPolicy("allowlist")))
        with mock.patch("virtuoso.agents.registry.shutil.which", return_value=sys.executable), \
                mock.patch.dict(os.environ, {"SSH_AUTH_SOCK": "/run/x"}):
            probes = registry.probe_runtime_requirements("codex")
        self.assertTrue(probes[0].available)
        self.assertEqual(probes[0].version, "clean")


class SettingsTests(unittest.TestCase):
    base = {"VIRTUOSO_REPOSITORY_ROOT": "/tmp/virtuoso-settings-test", "VIRTUOSO_PROJECTS_ROOT": "/tmp/virtuoso-settings-test/p"}

    def settings(self, **extra):
        return Settings.from_environment({**self.base, **extra})

    def test_default_is_allowlist(self):
        settings = self.settings()
        self.assertEqual(settings.agent_environment_mode, "allowlist")
        self.assertTrue(settings.agent_environment_policy().controlled)
        self.assertFalse(settings.sanitized_summary()["agent_environment_insecure"])

    def test_allowlist_from_environment(self):
        settings = self.settings(
            VIRTUOSO_AGENT_ENV_MODE="allowlist",
            VIRTUOSO_AGENT_ENV_PASSTHROUGH="TZ, LC_MESSAGES",
            VIRTUOSO_AGENT_PATH="/opt/agent/bin",
            VIRTUOSO_AGENT_HOME="/var/lib/agent",
        )
        policy = settings.agent_environment_policy()
        self.assertTrue(policy.controlled)
        self.assertEqual(policy.passthrough, ("TZ", "LC_MESSAGES"))
        self.assertEqual(settings.sanitized_summary()["agent_environment_mode"], "allowlist")

    def test_invalid_settings_fail_closed(self):
        for extra in (
            {"VIRTUOSO_AGENT_ENV_MODE": "maybe"},
            {"VIRTUOSO_AGENT_ENV_MODE": "allowlist", "VIRTUOSO_AGENT_ENV_PASSTHROUGH": "SSH_AUTH_SOCK"},
            {"VIRTUOSO_AGENT_ENV_MODE": "allowlist", "VIRTUOSO_AGENT_HOME": "relative"},
            {"VIRTUOSO_AGENT_ENV_MODE": "insecure-legacy-inherit", "VIRTUOSO_AGENT_PATH": "/opt/agent/bin"},
            {"VIRTUOSO_AGENT_ENV_MODE": "inherit"},
        ):
            with self.subTest(extra=extra), self.assertRaises(ConfigurationError):
                self.settings(**extra)


if __name__ == "__main__":
    unittest.main()
