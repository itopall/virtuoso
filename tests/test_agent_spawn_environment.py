"""P0.2: Codex / Claude Code spawns never inherit the daemon environment.

Every test is model-free: agents are fake process runners or small fake
executables that only dump their environment. All credentials are fake.
"""

import io
import json
import logging
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from virtuoso.agents.antigravity import AntigravityAdapter
from virtuoso.agents.base import BaseAgentAdapter
from virtuoso.agents.claude import ClaudeAdapter
from virtuoso.agents.codex import CodexAdapter
from virtuoso.agents.environment import (
    CREDENTIAL_VARIABLES,
    AgentEnvironmentError,
    AgentEnvironmentPolicy,
    EnvironmentControlledProcessRunner,
    is_denied,
)
from virtuoso.agents.registry import AgentConfigError, AgentDefinition, AgentRegistry
from virtuoso.bootstrap import _with_agent_environment
from virtuoso.configuration import ConfigurationError, Settings
from virtuoso.core.models import ExecutionResult
from virtuoso.process import ProcessRunner

FAKE_ANTHROPIC = "sk-ant-FAKE-p02-anthropic-0000"
FAKE_CLAUDE_OAUTH = "FAKE-p02-claude-oauth-1111"
FAKE_OPENAI = "sk-FAKE-p02-openai-2222"
FAKE_MESSAGING = "FAKE-p02-messaging-3333"
FAKE_GH = "ghp_FAKEp02github4444"
FAKE_TELEGRAM = "FAKE-p02-telegram-5555"
FAKE_PROXY_SECRET = "FAKEp02proxypass6666"
FAKE_SECRETS = (
    FAKE_ANTHROPIC, FAKE_CLAUDE_OAUTH, FAKE_OPENAI, FAKE_MESSAGING, FAKE_GH,
    FAKE_TELEGRAM, FAKE_PROXY_SECRET,
)

# What a compromised or careless daemon environment could contain.
POISON = {
    "SSH_AUTH_SOCK": "/run/user/1000/ssh-agent.sock",
    "SSH_AGENT_PID": "4242",
    "DISPLAY": ":0",
    "XAUTHORITY": "/home/daemon/.Xauthority",
    "WAYLAND_DISPLAY": "wayland-0",
    "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
    "XDG_RUNTIME_DIR": "/run/user/1000",
    "LD_PRELOAD": "/tmp/evil.so",
    "LD_LIBRARY_PATH": "/tmp/evil-lib",
    "PYTHONPATH": "/tmp/evil-py",
    "PYTHONSTARTUP": "/tmp/evil-startup.py",
    "NODE_OPTIONS": "--require /tmp/evil.js",
    "NODE_PATH": "/tmp/evil-node",
    "BASH_ENV": "/tmp/evil.sh",
    "GIT_SSH_COMMAND": "ssh -i /home/daemon/.ssh/id_rsa",
    "HTTP_PROXY": "http://user:" + FAKE_PROXY_SECRET + "@injected.invalid:3128",
    "HTTPS_PROXY": "http://user:" + FAKE_PROXY_SECRET + "@injected.invalid:3128",
    "http_proxy": "http://injected.invalid:3128",
    "https_proxy": "http://injected.invalid:3128",
    "ALL_PROXY": "socks5://injected.invalid:1080",
    "ANTHROPIC_API_KEY": FAKE_ANTHROPIC,
    "ANTHROPIC_BASE_URL": "https://anthropic-proxy.invalid",
    "CLAUDE_CODE_OAUTH_TOKEN": FAKE_CLAUDE_OAUTH,
    "CLAUDE_CODE_MESSAGING_TOKEN": FAKE_MESSAGING,
    "OPENAI_API_KEY": FAKE_OPENAI,
    "OPENAI_BASE_URL": "https://openai-proxy.invalid",
    "GH_TOKEN": FAKE_GH,
    "TELEGRAM_TOKEN": FAKE_TELEGRAM,
    "VIRTUOSO_WEB_PRINCIPAL": "operator:pilot",
}


def daemon_environment(tmp, **extra):
    """A complete hostile daemon environment with a usable base."""
    return {
        "PATH": os.pathsep.join([str(tmp), "/usr/bin", "/bin"]),
        "HOME": "/home/daemon",
        "LANG": "C.UTF-8",
        "TMPDIR": "/tmp",
        **POISON,
        **extra,
    }


BASE_EXPECTED = ("PATH", "HOME", "LANG", "TMPDIR")


class RecordingRunner:
    """Fake process runner: records every spawn, answers Codex probes."""

    def __init__(self):
        self.calls = []

    def run(self, argv, **kwargs):
        arguments = list(argv)
        self.calls.append((arguments, kwargs))
        if arguments[-1] == "--help":
            return ExecutionResult(True, "fake", 0, stdout=(
                "Run Codex non-interactively\n--sandbox read-only workspace-write\n"
                "--ask-for-approval never\n--cd --ephemeral --ignore-user-config --color\n"
            ))
        if arguments[-1] == "--version":
            return ExecutionResult(True, "fake", 0, stdout="codex-cli 0.147.0")
        return ExecutionResult(True, "fake", 0, stdout="done")

    def spawns(self):
        return [kwargs for argv, kwargs in self.calls if argv[-1] not in ("--version", "--help")]

    def probes(self):
        return [kwargs for argv, kwargs in self.calls if argv[-1] in ("--version", "--help")]


def make_executable(directory, name):
    path = Path(directory) / name
    path.write_text("#!/bin/sh\nexit 97\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def workspace(tmp):
    project = Path(tmp) / "project"
    project.mkdir()
    task = project / "task.md"
    task.write_text("# task\n")
    # Agent-controlled workspace content must not influence the environment.
    (project / ".env").write_text("SSH_AUTH_SOCK=/agent/controlled\nOPENAI_API_KEY=agent\n")
    (project / ".virtuoso-delegations.json").write_text(json.dumps({
        "schema_version": 1, "environment": {"LD_PRELOAD": "/agent.so"},
        "passthrough": ["SSH_AUTH_SOCK"],
    }))
    return task, project


BOTH_KINDS = (
    ("claude", ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")),
    ("codex", ("OPENAI_API_KEY",)),
)


class FakeRunnerSpawnTests(unittest.TestCase):
    """Adapter -> runner contract, observed through a fake process runner."""

    def execute(self, adapter_class, policy=None, extra_env=None, key=None):
        with tempfile.TemporaryDirectory() as tmp:
            kind = adapter_class.credential_kind or "agy"
            make_executable(tmp, kind)
            runner = RecordingRunner()
            adapter = adapter_class(
                key or kind, kind, kind, 5, process_runner=runner,
                environment_policy=policy,
            )
            task, project = workspace(tmp)
            env = daemon_environment(tmp, **(extra_env or {}))
            with mock.patch.dict(os.environ, env, clear=True):
                result = adapter.execute(task, project)
            return result, runner, env

    def assert_exact(self, kwargs, env, names):
        self.assertIs(kwargs["inherit_environment"], False)
        self.assertEqual(kwargs["environment"], {name: env[name] for name in names})

    def test_codex_and_claude_spawn_with_exact_allowlist_by_default(self):
        for adapter_class in (CodexAdapter, ClaudeAdapter):
            with self.subTest(adapter=adapter_class.__name__):
                result, runner, env = self.execute(adapter_class)
                self.assertTrue(result.success, result.stderr)
                spawns = runner.spawns()
                self.assertEqual(len(spawns), 1)
                self.assert_exact(spawns[0], env, BASE_EXPECTED)
                for probe in runner.probes():
                    self.assert_exact(probe, env, BASE_EXPECTED)

    def test_poisoned_daemon_environment_never_reaches_agent(self):
        for adapter_class in (CodexAdapter, ClaudeAdapter):
            with self.subTest(adapter=adapter_class.__name__):
                _, runner, _ = self.execute(adapter_class)
                for argv, kwargs in runner.calls:
                    passed = kwargs["environment"]
                    for name in POISON:
                        self.assertNotIn(name, passed)
                    self.assertFalse(set(FAKE_SECRETS) & set(passed.values()))

    def test_each_kind_gets_only_its_own_configured_credentials(self):
        policy = AgentEnvironmentPolicy(credentials=BOTH_KINDS)
        _, claude_runner, env = self.execute(ClaudeAdapter, policy)
        self.assert_exact(
            claude_runner.spawns()[0], env,
            (*BASE_EXPECTED, "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
        )
        _, codex_runner, env = self.execute(CodexAdapter, policy)
        self.assert_exact(codex_runner.spawns()[0], env, (*BASE_EXPECTED, "OPENAI_API_KEY"))
        # Probes never receive credentials.
        for probe in codex_runner.probes() + claude_runner.probes():
            self.assertNotIn(FAKE_OPENAI, probe["environment"].values())
            self.assertNotIn(FAKE_ANTHROPIC, probe["environment"].values())

    def test_credential_kind_follows_adapter_class_not_config_key(self):
        policy = AgentEnvironmentPolicy(credentials=BOTH_KINDS)
        _, runner, env = self.execute(CodexAdapter, policy, key="claude")
        passed = runner.spawns()[0]["environment"]
        self.assertEqual(passed["OPENAI_API_KEY"], FAKE_OPENAI)
        self.assertNotIn("ANTHROPIC_API_KEY", passed)

    def test_kinds_without_credentials_get_none(self):
        policy = AgentEnvironmentPolicy(credentials=BOTH_KINDS)
        _, runner, env = self.execute(AntigravityAdapter, policy)
        for argv, kwargs in runner.calls:
            self.assertIs(kwargs["inherit_environment"], False)
            # agy's only extra is its auto-updater switch (#207), no credential.
            self.assertEqual(set(kwargs["environment"]),
                             set(BASE_EXPECTED) | {"AGY_CLI_DISABLE_AUTO_UPDATE"})
            self.assertEqual(kwargs["environment"]["AGY_CLI_DISABLE_AUTO_UPDATE"], "1")

    def test_operator_proxy_replaces_injected_proxy(self):
        policy = AgentEnvironmentPolicy(proxy="http://proxy.internal:3128", no_proxy="localhost,127.0.0.1")
        _, runner, env = self.execute(ClaudeAdapter, policy)
        passed = runner.spawns()[0]["environment"]
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            self.assertEqual(passed[name], "http://proxy.internal:3128")
        self.assertEqual(passed["NO_PROXY"], "localhost,127.0.0.1")
        self.assertNotIn("ALL_PROXY", passed)

    def test_missing_configured_credential_fails_closed_before_any_spawn(self):
        policy = AgentEnvironmentPolicy(credentials=BOTH_KINDS)
        result, runner, _ = self.execute(ClaudeAdapter, policy, extra_env={"CLAUDE_CODE_OAUTH_TOKEN": ""})
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "agent_environment_invalid")
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", result.stderr)
        self.assertEqual(runner.calls, [])

    def test_missing_home_or_path_fails_closed(self):
        for name in ("HOME", "PATH"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                make_executable(tmp, "claude")
                runner = RecordingRunner()
                adapter = ClaudeAdapter("claude", "Claude", "claude", 5, process_runner=runner)
                task, project = workspace(tmp)
                env = daemon_environment(tmp)
                del env[name]
                with mock.patch.dict(os.environ, env, clear=True):
                    result = adapter.execute(task, project)
                    capability = adapter.detect()
                self.assertEqual(result.error_type, "agent_environment_invalid")
                self.assertIn(name, result.stderr)
                self.assertFalse(capability.available)
                self.assertEqual(runner.calls, [])

    def test_legacy_mode_is_explicit_and_inherits(self):
        policy = AgentEnvironmentPolicy("insecure-legacy-inherit")
        self.assertTrue(policy.insecure)
        _, runner, _ = self.execute(ClaudeAdapter, policy)
        spawn = runner.spawns()[0]
        self.assertIsNone(spawn["environment"])
        self.assertIs(spawn["inherit_environment"], True)

    def test_adapter_rejects_foreign_policy_objects(self):
        with self.assertRaises(TypeError):
            ClaudeAdapter("claude", "Claude", "claude", 5, environment_policy={"mode": "allowlist"})


class PolicyValidationTests(unittest.TestCase):
    def test_credential_table_is_disjoint_and_not_passthrough(self):
        seen = [name for names in CREDENTIAL_VARIABLES.values() for name in names]
        self.assertEqual(len(seen), len(set(seen)))
        for name in seen:
            with self.subTest(name=name), self.assertRaises(ValueError):
                AgentEnvironmentPolicy(passthrough=(name,))

    def test_cross_kind_and_unknown_credentials_are_rejected(self):
        for credentials in (
            (("claude", ("OPENAI_API_KEY",)),),
            (("codex", ("ANTHROPIC_API_KEY",)),),
            (("claude", ("CLAUDE_CODE_MESSAGING_TOKEN",)),),
            (("claude", ("SSH_AUTH_SOCK",)),),
            (("antigravity", ("GEMINI_API_KEY",)),),
            (("claude", ("ANTHROPIC_API_KEY",)), ("claude", ("ANTHROPIC_BASE_URL",))),
        ):
            with self.subTest(credentials=credentials), self.assertRaises(ValueError):
                AgentEnvironmentPolicy(credentials=credentials)

    def test_generic_passthrough_cannot_carry_secrets_proxies_or_loaders(self):
        for name in ("HTTPS_PROXY", "NO_PROXY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY",
                     "MY_SERVICE_PASSWORD", "LD_LIBRARY_PATH", "GIT_SSH_COMMAND",
                     "XDG_RUNTIME_DIR", "BASH_FUNC_x%%", "NPM_CONFIG_SCRIPT_SHELL"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                AgentEnvironmentPolicy(passthrough=(name,))

    def test_legacy_mode_cannot_be_combined_with_allowlist_settings(self):
        for extra in ({"credentials": BOTH_KINDS}, {"proxy": "http://p:1"}, {"passthrough": ("TZ",)}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                AgentEnvironmentPolicy("insecure-legacy-inherit", **extra)

    def test_bad_proxy_is_rejected_without_echoing_it(self):
        with self.assertRaises(ValueError) as caught:
            AgentEnvironmentPolicy(proxy="socks5://u:" + FAKE_PROXY_SECRET + "@h:1")
        self.assertNotIn(FAKE_PROXY_SECRET, str(caught.exception))
        self.assertNotIn(FAKE_PROXY_SECRET, repr(AgentEnvironmentPolicy(proxy="http://u:" + FAKE_PROXY_SECRET + "@h:1")))

    def test_build_for_agent_reports_names_not_values(self):
        policy = AgentEnvironmentPolicy(credentials=(("codex", ("OPENAI_API_KEY",)),))
        with self.assertRaises(AgentEnvironmentError) as caught:
            policy.build_for_agent("codex", include_credentials=True, source={"PATH": "/bin", "HOME": "/h"})
        self.assertIn("OPENAI_API_KEY", str(caught.exception))


class SettingsTests(unittest.TestCase):
    base = {"VIRTUOSO_REPOSITORY_ROOT": "/tmp/virtuoso-p02", "VIRTUOSO_PROJECTS_ROOT": "/tmp/virtuoso-p02/p"}

    def settings(self, **extra):
        return Settings.from_environment({**self.base, **extra})

    def test_explicit_per_kind_credentials_proxy_and_summary(self):
        settings = self.settings(
            VIRTUOSO_AGENT_CREDENTIALS_CLAUDE="ANTHROPIC_API_KEY",
            VIRTUOSO_AGENT_CREDENTIALS_CODEX="OPENAI_API_KEY, OPENAI_BASE_URL",
            VIRTUOSO_AGENT_PROXY="http://u:" + FAKE_PROXY_SECRET + "@proxy.internal:3128",
            VIRTUOSO_AGENT_NO_PROXY="localhost",
            OPENAI_API_KEY=FAKE_OPENAI,
        )
        policy = settings.agent_environment_policy()
        self.assertEqual(policy.credential_names("claude"), ("ANTHROPIC_API_KEY",))
        self.assertEqual(policy.credential_names("codex"), ("OPENAI_API_KEY", "OPENAI_BASE_URL"))
        summary = json.dumps(settings.sanitized_summary())
        for text in (summary, repr(settings), repr(policy)):
            self.assertNotIn(FAKE_PROXY_SECRET, text)
            self.assertNotIn(FAKE_OPENAI, text)
        self.assertIn("OPENAI_API_KEY", summary)
        self.assertTrue(settings.sanitized_summary()["agent_proxy_configured"])

    def test_invalid_environment_settings_fail_closed(self):
        for extra in (
            {"VIRTUOSO_AGENT_ENV_MODE": "inherit"},
            {"VIRTUOSO_AGENT_CREDENTIALS_CLAUDE": "OPENAI_API_KEY"},
            {"VIRTUOSO_AGENT_CREDENTIALS_ANTIGRAVITY": "GEMINI_API_KEY"},
            {"VIRTUOSO_AGENT_ENV_PASSTHROUGH": "OPENAI_API_KEY"},
            {"VIRTUOSO_AGENT_ENV_PASSTHROUGH": "HTTPS_PROXY"},
            {"VIRTUOSO_AGENT_PROXY": "not a url"},
            {"VIRTUOSO_AGENT_ENV_MODE": "insecure-legacy-inherit",
             "VIRTUOSO_AGENT_CREDENTIALS_CODEX": "OPENAI_API_KEY"},
        ):
            with self.subTest(extra=sorted(extra)), self.assertRaises(ConfigurationError):
                self.settings(**extra)

    def test_legacy_mode_is_reported_insecure(self):
        settings = self.settings(VIRTUOSO_AGENT_ENV_MODE="insecure-legacy-inherit")
        self.assertTrue(settings.sanitized_summary()["agent_environment_insecure"])


FAKE_AGENT = r'''#!{python} -I
import json, os, sys
args = sys.argv[1:]
if args == ["--version"]:
    print({version!r}); sys.exit(0)
if args and args[-1] == "--help":
    print("Run Codex non-interactively --sandbox read-only workspace-write "
          "--ask-for-approval never --cd --ephemeral --ignore-user-config --color")
    sys.exit(0)
if args and args[-1] == "--version":
    sys.exit(0)
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "spawned.json"), "w") as out:
    json.dump(dict(os.environ), out)
print("fake agent done")
'''


class RealChildEnvIMinusTests(unittest.TestCase):
    """``env -i`` semantics against real (fake) agent executables via bootstrap wiring."""

    def run_agent(self, key, adapter_path, executable, version, settings_env):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            agent = bin_dir / executable
            agent.write_text(FAKE_AGENT.format(python=sys.executable, version=version))
            agent.chmod(0o700)
            task, project = workspace(tmp)
            # A file login at the daemon home: a run without any login is
            # refused before the agent starts (#172).
            daemon_home = Path(tmp) / "daemon-home"
            for login in (".claude/.credentials.json", ".codex/auth.json"):
                (daemon_home / login).parent.mkdir(parents=True, exist_ok=True)
                (daemon_home / login).write_text("{}")
            env = daemon_environment(bin_dir, LC_ALL="C.UTF-8", HOME=str(daemon_home))
            settings = Settings.from_environment({
                "VIRTUOSO_REPOSITORY_ROOT": tmp, "VIRTUOSO_PROJECTS_ROOT": tmp, **settings_env,
            })
            registry = AgentRegistry(
                [AgentDefinition(key, adapter_path, key, True, executable, 20)], default_agent=key,
            )
            _with_agent_environment(registry, settings)
            stream = io.StringIO()
            handler = logging.StreamHandler(stream)
            root = logging.getLogger()
            root.addHandler(handler)
            previous = root.level
            root.setLevel(logging.DEBUG)
            try:
                with mock.patch.dict(os.environ, env, clear=True):
                    result = registry.get(key).execute(task, project)
            finally:
                root.removeHandler(handler)
                root.setLevel(previous)
            self.assertTrue(result.success, result.stderr)
            seen = json.loads((bin_dir / "spawned.json").read_text())
            # Run homes are on by default: HOME is a fresh home for this one
            # execution (virtuoso/agent_home.py), gone once it ends; every
            # other variable is exactly the allowlist.
            runs = Path(tmp).resolve() / ".virtuoso" / "agent-homes" / "runs"
            run_home = Path(seen["HOME"])
            self.assertEqual(run_home.parent, runs)
            self.assertTrue(run_home.name.startswith(f"{key}-"), run_home)
            self.assertFalse(run_home.exists(), "the run home outlived the run")
            seen["HOME"] = env["HOME"]
            return seen, env, result, stream.getvalue()

    def test_claude_child_sees_exactly_allowlist_plus_own_credentials(self):
        seen, env, result, logs = self.run_agent(
            "claude", "virtuoso.agents.claude:ClaudeAdapter", "claude", "2.0.0 (Claude Code)",
            {"VIRTUOSO_AGENT_CREDENTIALS_CLAUDE": "ANTHROPIC_API_KEY",
             "VIRTUOSO_AGENT_CREDENTIALS_CODEX": "OPENAI_API_KEY"},
        )
        expected = {name: env[name] for name in (*BASE_EXPECTED, "LC_ALL", "ANTHROPIC_API_KEY")}
        self.assertEqual(seen, expected)
        blob = json.dumps(result.to_dict()) + logs
        for secret in FAKE_SECRETS:
            self.assertNotIn(secret, blob)

    def test_codex_child_sees_exactly_allowlist_plus_own_credentials(self):
        seen, env, result, logs = self.run_agent(
            "codex", "virtuoso.agents.codex:CodexAdapter", "codex", "codex-cli 0.147.0",
            {"VIRTUOSO_AGENT_CREDENTIALS_CLAUDE": "ANTHROPIC_API_KEY",
             "VIRTUOSO_AGENT_CREDENTIALS_CODEX": "OPENAI_API_KEY"},
        )
        expected = {name: env[name] for name in (*BASE_EXPECTED, "LC_ALL", "OPENAI_API_KEY")}
        self.assertEqual(seen, expected)
        blob = json.dumps(result.to_dict()) + logs
        for secret in FAKE_SECRETS:
            self.assertNotIn(secret, blob)

    def test_default_settings_child_gets_no_credentials_at_all(self):
        seen, env, _, _ = self.run_agent(
            "claude", "virtuoso.agents.claude:ClaudeAdapter", "claude", "2.0.0 (Claude Code)", {},
        )
        self.assertEqual(seen, {name: env[name] for name in (*BASE_EXPECTED, "LC_ALL")})


class FixedEnvironmentThroughControlledRunnerTests(unittest.TestCase):
    """#207: 8ebea5e gave agy PYTHONDONTWRITEBYTECODE as a fixed variable.
    The fake runners above accept any name, so only the installed service
    found that EnvironmentControlledProcessRunner refuses it: agy's detect
    raised during routing and every task failed. These run the real
    controlled runner with only the process spawn faked."""

    def test_no_adapter_fixes_a_denied_variable(self):
        for adapter_class in (ClaudeAdapter, CodexAdapter, AntigravityAdapter):
            for name in adapter_class.fixed_environment:
                with self.subTest(adapter=adapter_class.__name__, name=name):
                    self.assertFalse(is_denied(name))

    def test_agy_detect_passes_the_controlled_runner(self):
        def spawn(runner, argv, **kwargs):
            arguments = list(argv)
            if arguments[-1] == "--help":
                return ExecutionResult(True, "fake", 0, stdout="--mode accept-edits plan --print --sandbox")
            return ExecutionResult(True, "fake", 0, stdout="1.5.25")

        with tempfile.TemporaryDirectory() as tmp:
            make_executable(tmp, "agy")
            policy = AgentEnvironmentPolicy(path=tmp)
            adapter = AntigravityAdapter(
                "antigravity", "Antigravity", "agy", 5,
                process_runner=EnvironmentControlledProcessRunner(policy),
                environment_policy=policy,
            )
            with mock.patch.object(ProcessRunner, "run", autospec=True, side_effect=spawn) as spawned:
                capability = adapter.detect()
        self.assertTrue(capability.supported, capability.reason)
        for call in spawned.call_args_list:
            self.assertEqual(call.kwargs["environment"]["AGY_CLI_DISABLE_AUTO_UPDATE"], "1")
            self.assertFalse(any(is_denied(name) for name in call.kwargs["environment"]))


class RegistryBindingTests(unittest.TestCase):
    def registry(self):
        definition = AgentDefinition("claude", "virtuoso.agents.claude:ClaudeAdapter", "Claude", True, "claude", 5)
        return AgentRegistry([definition], default_agent="claude")

    def test_policy_is_bound_to_configured_adapters(self):
        registry = self.registry()
        policy = AgentEnvironmentPolicy(credentials=BOTH_KINDS)
        registry.use_environment_policy(policy)
        self.assertIs(registry.get("claude").environment_policy, policy)

    def test_unbound_registry_still_defaults_to_allowlist(self):
        adapter = self.registry().get("claude")
        self.assertTrue(adapter.environment_policy.controlled)
        self.assertEqual(adapter.environment_policy.credentials, ())

    def test_policy_cannot_change_after_adapters_exist(self):
        registry = self.registry()
        registry.get("claude")
        with self.assertRaises(AgentConfigError):
            registry.use_environment_policy(AgentEnvironmentPolicy())

    def test_legacy_mode_logs_insecure_warning(self):
        settings = Settings.from_environment({
            "VIRTUOSO_REPOSITORY_ROOT": "/tmp/virtuoso-p02", "VIRTUOSO_PROJECTS_ROOT": "/tmp/virtuoso-p02/p",
            "VIRTUOSO_AGENT_ENV_MODE": "insecure-legacy-inherit",
        })
        with self.assertLogs("virtuoso.bootstrap", level="WARNING") as logs:
            _with_agent_environment(self.registry(), settings)
        self.assertIn("insecure", "\n".join(logs.output))


class GenericProcessRunnerCompatibilityTests(unittest.TestCase):
    """Daemon-trusted children keep the historical ProcessRunner semantics."""

    script = "import os,sys; sys.stdout.write(os.environ.get('P02_TRUSTED_MARKER','absent'))"

    def test_generic_runner_still_inherits_by_default(self):
        with mock.patch.dict(os.environ, {"P02_TRUSTED_MARKER": "present"}):
            result = ProcessRunner().run([sys.executable, "-I", "-c", self.script], actor="trusted", timeout_seconds=10)
        self.assertEqual(result.stdout, "present")

    def test_generic_runner_explicit_env_minus_i(self):
        with mock.patch.dict(os.environ, {"P02_TRUSTED_MARKER": "present"}):
            result = ProcessRunner().run(
                [sys.executable, "-I", "-c", "import os,sys,json; sys.stdout.write(json.dumps(dict(os.environ)))"],
                actor="trusted", timeout_seconds=10,
                environment={"LC_ALL": "C.UTF-8"}, inherit_environment=False,
            )
        self.assertEqual(json.loads(result.stdout), {"LC_ALL": "C.UTF-8"})

    def test_base_adapter_default_runner_is_generic(self):
        self.assertIs(type(ClaudeAdapter("c", "C", "claude", 5).process_runner), ProcessRunner)
        self.assertTrue(issubclass(ClaudeAdapter, BaseAgentAdapter))


if __name__ == "__main__":
    unittest.main()
