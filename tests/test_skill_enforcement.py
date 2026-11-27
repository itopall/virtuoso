"""Strict skill enforcement (ADR 0030, Phase 24D.5).

Phase 24D.4 showed live that Claude Code auto-allows a plain built-in
plugin skill no rule approves, so --allowedTools alone does not keep other
skills out. These tests hold the answer apart in its two parts:

- prevention: deny rules for the known built-in skills and the plugin
  switch (security and privacy plugins untouched);
- detection: a run whose output shows a call to an undelivered skill
  (skill_use.unexpected > 0) is rejected, never retried elsewhere;

and the gate over both: until a live run proves the prevention, production
Claude skill runs are refused before the process starts (fail closed).

Synthetic only: fake runners, temporary trees, no model call."""

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from test_skill_bundle import DAEMON, AdapterLayout

from virtuoso.agents.claude import ClaudeAdapter
from virtuoso.agents.codex import CodexAdapter
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.core.models import BoxEvidence, ExecutionResult, WorkspaceAccessPolicy
from virtuoso.skill_bundle import (
    CLAUDE_DENIED_SKILLS,
    CLAUDE_DISABLED_PLUGINS,
    CLAUDE_PROTECTED_PLUGINS,
    CLAUDE_SKILL_SETTINGS,
    REASON_CODES,
    REASON_ENFORCEMENT_UNVERIFIED,
    SKILL_AGENT_UNVERIFIED,
    SKILL_POLICY_VIOLATION,
    SkillBundlePolicy,
    skill_use,
)


def stream(*events):
    return "\n".join(json.dumps(event) for event in events) + "\n"


PLUGIN_CALL = stream(
    {"type": "system", "subtype": "init"},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "a", "name": "Skill", "input": {"skill": "plugin-authoring"}},
        {"type": "tool_use", "id": "b", "name": "Skill", "input": {"skill": "diagnosing-bugs"}}]}},
    {"type": "user", "message": {"content": [{"type": "text", "text": "PLUGIN-SKILL-BODY"}]}},
    {"type": "result", "subtype": "success", "result": "PLUGIN-RESULT-TEXT done"},
)


class PreventionTests(unittest.TestCase):
    """Deny rules and the plugin switch, as written; whether Claude honours
    them is a live question (the gate below)."""

    def command(self, names):
        adapter = ClaudeAdapter("claude", "Claude", "claude", 20)
        access = WorkspaceAccessPolicy.for_workspace(Path("/w"), mutation_required=False)
        return adapter._build_execution_command("claude", "p", Path("/w"), access,
                                                skills_enabled=bool(names), skill_names=names)

    def test_every_known_builtin_skill_is_denied_by_name(self):
        argv = self.command(("diagnosing-bugs",))
        denied = argv[argv.index("--disallowedTools") + 1]
        self.assertEqual(denied, ",".join(f"Skill({name})" for name in CLAUDE_DENIED_SKILLS))
        self.assertIn("Skill(plugin-authoring)", denied)
        # The routed skill stays pre-approved, and the deny list comes before
        # the prompt (after "--" everything is the prompt).
        self.assertIn("Skill(diagnosing-bugs)", argv[argv.index("--allowedTools") + 1])
        self.assertLess(argv.index("--disallowedTools"), argv.index("--"))

    def test_a_delivered_skill_is_never_denied(self):
        argv = self.command(("design",))
        denied = argv[argv.index("--disallowedTools") + 1]
        self.assertNotIn("Skill(design)", denied)
        self.assertIn("Skill(design)", argv[argv.index("--allowedTools") + 1])

    def test_no_deny_rules_without_delivered_skills(self):
        self.assertNotIn("--disallowedTools", self.command(()))

    def test_only_non_security_plugins_are_switched_off(self):
        plugins = CLAUDE_SKILL_SETTINGS["enabledPlugins"]
        self.assertEqual(set(plugins), set(CLAUDE_DISABLED_PLUGINS))
        self.assertTrue(all(value is False for value in plugins.values()))
        self.assertFalse(set(CLAUDE_DISABLED_PLUGINS) & set(CLAUDE_PROTECTED_PLUGINS))
        for plugin in CLAUDE_DISABLED_PLUGINS:
            for word in ("sec", "privacy", "hipaa", "telemetry"):
                self.assertNotIn(word, plugin)
        # The earlier restrictions are kept.
        for key in ("disableSkillShellExecution", "disableBundledSkills", "disableDirectMcpSkills"):
            self.assertIs(CLAUDE_SKILL_SETTINGS[key], True)


class DetectionTests(unittest.TestCase):
    """unexpected > 0 rejects the result, for any CLI's observation."""

    def result(self, observed, *, stdout="agent output", error_type=None, success=True):
        result = ExecutionResult(success, "x", 0, stdout=stdout, error_type=error_type)
        result.box_evidence = BoxEvidence(
            box_mode="required", boxed=True, box_runtime="bwrap", box_network="none",
            run_home_isolated=True, skill_use=observed)
        return result

    def test_unexpected_call_rejects_the_result_and_drops_its_output(self):
        for source in ("claude-stream-json", "codex-json"):
            result = self.result(skill_use("not_observed", source=source, unexpected=2))
            ClaudeAdapter._reject_skill_violation(result)
            self.assertFalse(result.success)
            self.assertEqual(result.error_type, SKILL_POLICY_VIOLATION)
            self.assertEqual(result.stdout, "")
            self.assertIn("2 call(s)", result.stderr)

    def test_violation_replaces_quota(self):
        result = self.result(skill_use("not_observed", source="claude-stream-json", unexpected=1),
                             success=False, error_type="quota")
        ClaudeAdapter._reject_skill_violation(result)
        self.assertEqual(result.error_type, SKILL_POLICY_VIOLATION)

    def test_clean_or_unobservable_runs_are_untouched(self):
        for observed in (None, skill_use("not_observable"),
                         skill_use("not_observed", source="codex-json", unexpected=0)):
            result = self.result(observed)
            ClaudeAdapter._reject_skill_violation(result)
            self.assertTrue(result.success)
            self.assertIsNone(result.error_type)
            self.assertEqual(result.stdout, "agent output")
        bare = ExecutionResult(True, "x", 0, stdout="ok")
        ClaudeAdapter._reject_skill_violation(bare)
        self.assertTrue(bare.success)


class GateTests(AdapterLayout):
    """Production Claude: skill runs refused before the process starts."""

    claude_enforcement_verified = False

    def run_adapter(self, capabilities, *, skill_policy=None, stdout=""):
        calls = []

        class Runner:
            def run(self, argv, **kwargs):
                if list(argv)[-1] == "--version":
                    return ExecutionResult(True, "claude", 0, stdout="2.0.0 (Claude Code)")
                calls.append(list(argv))
                return ExecutionResult(True, "claude", 0, stdout=stdout)

        adapter = self.adapter(Runner(), skill_policy=skill_policy)
        access = WorkspaceAccessPolicy.for_workspace(self.project, mutation_required=True)
        which = lambda name, path=None: "/usr/bin/bwrap" if name == "bwrap" else (str(self.bin / name) if name == "claude" else None)  # noqa: E731
        with mock.patch.dict(os.environ, DAEMON, clear=True), mock.patch("shutil.which", side_effect=which):
            return adapter.execute(self.task, self.project, workspace_access=access,
                                   task_capabilities=capabilities), calls

    def test_claude_enforcement_is_unverified_and_codex_unchanged(self):
        self.assertFalse(ClaudeAdapter.skill_enforcement_verified)
        self.assertTrue(CodexAdapter.skill_enforcement_verified)
        self.assertIn(REASON_ENFORCEMENT_UNVERIFIED, REASON_CODES)

    def test_routed_claude_run_is_refused_before_the_process(self):
        result, calls = self.run_adapter(("code.debug",))
        self.assertEqual(calls, [])
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, SKILL_AGENT_UNVERIFIED)
        evidence = result.box_evidence.to_dict()["skill_bundle"]
        self.assertEqual((evidence["status"], evidence["reason"]), ("refused", REASON_ENFORCEMENT_UNVERIFIED))
        self.assertFalse(result.box_evidence.boxed)
        self.assertNotIn(str(self.root), json.dumps(result.box_evidence.to_dict()))
        # No run home is left behind.
        runs = self.projects / ".virtuoso" / "agent-homes" / "runs"
        self.assertEqual([e for e in os.listdir(runs) if not e.endswith(".lock")] if runs.is_dir() else [], [])

    def test_zero_skill_and_off_claude_runs_are_unchanged(self):
        result, calls = self.run_adapter(("code.modify",), stdout="plain")
        self.assertTrue(result.success, result.stderr)
        self.assertEqual(result.box_evidence.skill_bundle["status"], "none_selected")
        self.assertNotIn("--disallowedTools", calls[0])
        self.assertNotIn("Skill", calls[0][calls[0].index("--tools") + 1])
        result, calls = self.run_adapter(("code.debug",), skill_policy=SkillBundlePolicy(), stdout="plain")
        self.assertTrue(result.success, result.stderr)
        self.assertIsNone(result.box_evidence.skill_bundle)
        self.assertEqual(result.stdout, "plain")


class VerifiedClaudeViolationTests(AdapterLayout):
    """With the gate lifted (a future, live-verified Claude), a plugin skill
    call that slipped through is still rejected end to end."""

    def test_plugin_skill_call_rejects_the_run_without_keeping_its_text(self):
        calls = []

        class Runner:
            def run(self, argv, **kwargs):
                if list(argv)[-1] == "--version":
                    return ExecutionResult(True, "claude", 0, stdout="2.0.0 (Claude Code)")
                calls.append(list(argv))
                return ExecutionResult(True, "claude", 0, stdout=PLUGIN_CALL)

        adapter = self.adapter(Runner())
        access = WorkspaceAccessPolicy.for_workspace(self.project, mutation_required=True)
        which = lambda name, path=None: "/usr/bin/bwrap" if name == "bwrap" else (str(self.bin / name) if name == "claude" else None)  # noqa: E731
        with mock.patch.dict(os.environ, DAEMON, clear=True), mock.patch("shutil.which", side_effect=which):
            result = adapter.execute(self.task, self.project, workspace_access=access,
                                     task_capabilities=("code.debug",))
        argv = calls[0]
        self.assertIn("Skill(plugin-authoring)", argv[argv.index("--disallowedTools") + 1])
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, SKILL_POLICY_VIOLATION)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.box_evidence.skill_use["unexpected"], 1)
        self.assertEqual(result.box_evidence.skill_use["invoked"], ["diagnosing-bugs"])
        encoded = json.dumps(result.to_dict())
        for secret in ("PLUGIN-SKILL-BODY", "PLUGIN-RESULT-TEXT"):
            self.assertNotIn(secret, encoded)


class NoFallbackTests(AdapterLayout):
    """A violation is never retried on another agent, even when the agent's
    fallback_on names it."""

    def setUp(self):
        super().setUp()
        codex = self.bin / "codex"
        codex.write_text("#!/bin/sh\nexit 0\n")
        codex.chmod(0o755)

    def test_violation_does_not_fall_back(self):
        from virtuoso.core.artifacts import ExecutionContextDelivery
        from virtuoso.core.events import EventDispatcher
        from virtuoso.core.orchestrator import Orchestrator
        from virtuoso.storage.project_store import ProjectStore
        from virtuoso.storage.task_store import TaskStore

        agents = []

        class Runner:
            def run(self, argv, **kwargs):
                argv = list(argv)
                name = Path(argv[0]).name
                if argv[1:] == ["--version"]:
                    return ExecutionResult(True, name, 0, stdout="2.0.0 (Claude Code)" if name == "claude"
                                           else "codex-cli 0.172.0")
                if name == "codex" and "--help" in argv:
                    return ExecutionResult(True, "codex", 0, stdout=(
                        "Run Codex non-interactively --cd --ephemeral --ignore-user-config --color --json "
                        "--sandbox read-only workspace-write --ask-for-approval never"))
                agents.append(name)
                if name == "claude":
                    # Also says "session limit": quota must not win over the violation.
                    return ExecutionResult(True, "claude", 0, stdout=PLUGIN_CALL.replace(
                        "done", "You've hit your session limit"))
                return ExecutionResult(True, "codex", 0, stdout="codex ran")

        debug = (AgentTaskCapability.CODE_DEBUG, AgentTaskCapability.CODE_MODIFY)
        registry = AgentRegistry([
            AgentDefinition("claude", "virtuoso.agents.claude:ClaudeAdapter", "Claude", True, "claude", 60,
                            fallback=["codex"], fallback_on=["quota", SKILL_POLICY_VIOLATION],
                            capabilities=debug),
            AgentDefinition("codex", "virtuoso.agents.codex:CodexAdapter", "Codex", True, "codex", 60,
                            capabilities=debug),
        ], default_agent="claude")
        registry.use_environment_policy(self.environment_policy())
        registry.use_process_runner(Runner())
        registry.use_box_policy(self.box_policy())
        registry.use_skill_policy(self.skill_policy)
        project = ProjectStore(self.project, allowed_root=self.projects)
        task_store = TaskStore(project)
        task = task_store.create_task("debug the parser", agent="claude")
        orchestrator = Orchestrator(registry, EventDispatcher())

        def context_factory(attempt, run_id, agent_key):
            return ExecutionContextDelivery(1, f"ctx_{attempt}", task.state.id, attempt,
                                            "sha256:test", "sha256:delivery", "# task\n")
        which = lambda name, path=None: "/usr/bin/bwrap" if name == "bwrap" else (str(self.bin / name) if name in ("claude", "codex") else None)  # noqa: E731
        with mock.patch.dict(os.environ, DAEMON, clear=True), mock.patch("shutil.which", side_effect=which), \
                mock.patch.object(CodexAdapter, "sandbox_unusable_roots", ()):
            outcome = orchestrator.execute_task(task_store, task.state.id, "claude",
                                                required_capabilities=("code.debug",),
                                                execution_context_factory=context_factory)
        self.assertFalse(outcome.success)
        self.assertEqual(agents, ["claude"], (outcome.result.error_type, outcome.result.stderr))
        self.assertEqual(outcome.result.error_type, SKILL_POLICY_VIOLATION)
        self.assertEqual(len(outcome.attempts), 1)


if __name__ == "__main__":
    unittest.main()
