"""ADR 0035 (#207): agy's run-home command allowlist and accept-edits mode.

Model-free. The allowlist content, the mode choice under the agent box and
the run home's settings.json are checked against the decisions that were
verified live (#207 comments of 2026-12-06); no agy binary is started.
"""

import json
import tempfile
import unittest
from pathlib import Path

from virtuoso.agent_box import AGENT_BOX_REQUIRED, AgentBoxPolicy
from virtuoso.agents.antigravity import (
    DENIED_GIT_SUBCOMMANDS,
    INSPECTION_COMMANDS,
    AntigravityAdapter,
    command_contract,
    command_permissions,
    validation_rule,
)
from virtuoso.agents.environment import AgentEnvironmentPolicy
from virtuoso.agents.registry import AgentConfigError, AgentDefinition, AgentRegistry
from virtuoso.core.models import WorkspaceAccessPolicy

SERVICE_UNITTEST = ("/srv/virtuoso/venv/bin/python", "-m", "unittest", "discover")
AGY_TOKEN = ".gemini/antigravity-cli/antigravity-oauth-token"
SETTINGS = ".gemini/antigravity-cli/settings.json"


def required_box() -> AgentBoxPolicy:
    return AgentBoxPolicy(AGENT_BOX_REQUIRED, projects_root=Path("/projects"))


class ValidationRuleTests(unittest.TestCase):
    def test_service_unittest_check_gives_named_python_rules(self):
        self.assertEqual(validation_rule(SERVICE_UNITTEST),
                         ["python3 -m unittest", "python -m unittest"])

    def test_test_runner_keeps_flags_and_stops_at_first_argument(self):
        self.assertEqual(validation_rule(["pytest", "-q", "tests"]), ["pytest -q"])
        self.assertEqual(validation_rule(["/usr/bin/make", "test"]), ["make"])

    def test_shells_launchers_and_bare_or_inline_python_never_become_rules(self):
        for command in (
            ["bash", "-c", "make test"], ["/bin/sh", "-c", "x"], ["/usr/bin/env", "python3", "-m", "x"],
            ["xargs", "pytest"], ["find", ".", "-exec", "x", ";"], ["git", "status"],
            ["npx", "jest"], ["uvx", "pytest"], ["sudo", "pytest"], ["node", "test.js"],
            ["python3"], ["python3", "x.py"], ["python3", "-c", "import x"],
            ["python3", "-m"], ["python3", "-c", "x", "-m", "unittest"],
            ["pytest*"], [],
        ):
            with self.subTest(command=command):
                self.assertEqual(validation_rule(command), [])


class CommandPermissionsTests(unittest.TestCase):
    def test_block_has_inspection_validation_and_git_denies(self):
        permissions = command_permissions([SERVICE_UNITTEST])
        self.assertEqual(set(permissions), {"allow", "deny"})
        self.assertEqual(
            permissions["allow"],
            [f"command({c})" for c in INSPECTION_COMMANDS]
            + ["command(python3 -m unittest)", "command(python -m unittest)"],
        )
        self.assertEqual(permissions["deny"],
                         [f"command(git {name})" for name in DENIED_GIT_SUBCOMMANDS])
        for name in ("push", "fetch", "commit", "config", "remote"):
            self.assertIn(f"command(git {name})", permissions["deny"])

    def test_no_wildcard_bare_interpreter_shell_or_bare_git_is_ever_allowed(self):
        hostile = [["bash", "-c", "x"], ["python3", "-c", "x"], ["*"], ["git", "push"]]
        allowed = command_permissions([SERVICE_UNITTEST, *hostile])["allow"]
        for rule in allowed:
            self.assertNotIn("*", rule)
            target = rule[len("command("):-1]
            self.assertNotIn(target, {"python", "python3", "bash", "sh", "env", "git", "find"})
            self.assertFalse(target.startswith(("bash", "sh ", "env", "find", "xargs")), rule)
        self.assertNotIn("command(git push)", allowed)

    def test_duplicate_checks_do_not_duplicate_rules(self):
        allowed = command_permissions([SERVICE_UNITTEST, SERVICE_UNITTEST])["allow"]
        self.assertEqual(allowed.count("command(python3 -m unittest)"), 1)


class ModeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name).resolve()

    def mode(self, adapter, mutation_required):
        access = WorkspaceAccessPolicy.for_workspace(self.workspace, mutation_required=mutation_required)
        argv = adapter.build_command("agy", "task", self.workspace, access)
        return argv[argv.index("--mode") + 1]

    def test_required_box_uses_accept_edits_for_read_only_tasks_too(self):
        adapter = AntigravityAdapter("antigravity", "Antigravity", "agy", 1, box_policy=required_box())
        self.assertEqual(self.mode(adapter, False), "accept-edits")
        self.assertEqual(self.mode(adapter, True), "accept-edits")

    def test_without_the_box_read_only_tasks_keep_plan_mode(self):
        # Nothing binds the workspace read-only without the box.
        adapter = AntigravityAdapter("antigravity", "Antigravity", "agy", 1)
        self.assertEqual(self.mode(adapter, False), "plan")
        self.assertEqual(self.mode(adapter, True), "accept-edits")


class CommandContractTests(unittest.TestCase):
    """#207 live finding: agy asked for `rm -rf __pycache__ && …` after a
    correct edit, and the first refusal ended the run. The prompt now states
    the rules; the run home still enforces them."""

    def test_contract_lists_exactly_the_allowed_commands(self):
        contract = command_contract([SERVICE_UNITTEST])
        for rule in command_permissions([SERVICE_UNITTEST])["allow"]:
            self.assertIn(f"`{rule[len('command('):-1]}`", contract)
        self.assertNotIn("`rm", contract)
        for name in DENIED_GIT_SUBCOMMANDS:
            self.assertNotIn(f"`git {name}`", contract)

    def test_contract_forbids_chaining_and_deleting(self):
        contract = command_contract(())
        for phrase in ("one command per call", "`&&`", "pipes", "Never", "delete", "__pycache__"):
            self.assertIn(phrase, contract)

    def test_every_prompt_ends_with_the_contract(self):
        adapter = AntigravityAdapter("antigravity", "Antigravity", "agy", 1)
        adapter.validation_commands = (SERVICE_UNITTEST,)
        prompt = adapter.build_prompt(Path("task.md"))
        self.assertIn("task.md", prompt)
        self.assertTrue(prompt.endswith(command_contract((SERVICE_UNITTEST,))))

    def test_fixed_environment_is_only_the_updater_switch(self):
        # 8ebea5e added PYTHONDONTWRITEBYTECODE here; the controlled runner
        # refuses PYTHON* names and every route failed (#207).
        self.assertEqual(dict(AntigravityAdapter.fixed_environment), {"AGY_CLI_DISABLE_AUTO_UPDATE": "1"})


class RunHomeSettingsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        self.home = base / "home"
        token = self.home / AGY_TOKEN
        token.parent.mkdir(parents=True)
        token.write_text("{}", encoding="utf-8")
        self.workspace = base / "work"
        self.workspace.mkdir()
        self.policy = AgentEnvironmentPolicy(
            path="/usr/bin", home=str(self.home), run_homes_root=str(base / "agent-homes"))
        self.environment = {"HOME": str(self.home), "PATH": "/usr/bin"}

    def settings_of(self, adapter):
        run = adapter._open_run_home(self.environment, self.workspace)
        assert run is not None
        try:
            return json.loads((run.path / SETTINGS).read_text(encoding="utf-8"))
        finally:
            run.finish()

    def test_run_home_settings_carry_the_permissions_block(self):
        adapter = AntigravityAdapter("antigravity", "Antigravity", "agy", 1,
                                     environment_policy=self.policy)
        adapter.validation_commands = (SERVICE_UNITTEST,)
        settings = self.settings_of(adapter)
        self.assertEqual(settings["trustedWorkspaces"], [str(self.workspace)])
        self.assertEqual(settings["permissions"], command_permissions([SERVICE_UNITTEST]))

    def test_persistent_settings_never_reach_the_run_home(self):
        persistent = self.home / SETTINGS
        persistent.write_text(json.dumps({"permissions": {"allow": ["command(*)"]}}), encoding="utf-8")
        adapter = AntigravityAdapter("antigravity", "Antigravity", "agy", 1,
                                     environment_policy=self.policy)
        settings = self.settings_of(adapter)
        self.assertNotIn("command(*)", settings["permissions"]["allow"])
        self.assertEqual(settings["permissions"], command_permissions(()))

    def test_without_validation_commands_only_inspection_is_allowed(self):
        adapter = AntigravityAdapter("antigravity", "Antigravity", "agy", 1,
                                     environment_policy=self.policy)
        allowed = self.settings_of(adapter)["permissions"]["allow"]
        self.assertEqual(allowed, [f"command({c})" for c in INSPECTION_COMMANDS])


class RegistryValidationCommandsTests(unittest.TestCase):
    def registry(self):
        return AgentRegistry([AgentDefinition(
            "antigravity", "virtuoso.agents.antigravity:AntigravityAdapter", "Antigravity",
            True, "agy", 60)], default_agent="antigravity")

    def test_registry_hands_validation_commands_to_adapters(self):
        registry = self.registry()
        registry.use_validation_commands([list(SERVICE_UNITTEST)])
        self.assertEqual(registry.get("antigravity").validation_commands, (SERVICE_UNITTEST,))

    def test_validation_commands_must_precede_adapters_and_be_non_empty(self):
        registry = self.registry()
        with self.assertRaises(AgentConfigError):
            registry.use_validation_commands([[]])
        registry.get("antigravity")
        with self.assertRaises(AgentConfigError):
            registry.use_validation_commands([list(SERVICE_UNITTEST)])

    def test_bootstrap_binding_passes_the_profile_commands(self):
        from virtuoso.bootstrap import _with_agent_environment
        from virtuoso.configuration import Settings

        with tempfile.TemporaryDirectory() as directory:
            settings = Settings.from_environment({"VIRTUOSO_PROJECTS_ROOT": str(Path(directory) / "p")})
            registry = _with_agent_environment(
                self.registry(), settings, validation_commands=[list(SERVICE_UNITTEST)])
        self.assertEqual(registry.get("antigravity").validation_commands, (SERVICE_UNITTEST,))


if __name__ == "__main__":
    unittest.main()
