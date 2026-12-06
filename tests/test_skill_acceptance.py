"""Conditional acceptance of the skill bundle (ADR 0030, Phase 24E).

- Claude CLI version allowlist: an untested version gets no skills, before
  its process starts (fail closed); zero-skill runs are unaffected.
- Init skill-list guard: a skill the CLI offers that is neither delivered
  nor a denied built-in rejects the run, called or not.
- Claude is the default agent and its skill runs stay refused: a task that
  needs skills is refused as ``skill_agent_unverified`` and, with the shipped
  configuration, continues on Codex with its skills; a task that needs none
  stays on Claude; a broken bundle or a policy violation never falls back.

Synthetic only: fake runners, temporary trees, no model call."""

import json
import os
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from test_skill_bundle import DAEMON, AdapterLayout

from virtuoso.agents.claude import ClaudeAdapter
from virtuoso.agents.codex import CodexAdapter
from virtuoso.agents.registry import AgentRegistry
from virtuoso.core.models import ExecutionResult, WorkspaceAccessPolicy
from virtuoso.skill_bundle import (
    CLAUDE_DENIED_SKILLS,
    CLAUDE_SKILL_TESTED_VERSIONS,
    REASON_CLI_VERSION_UNTESTED,
    REASON_CODES,
    REASON_ENFORCEMENT_UNVERIFIED,
    SKILL_AGENT_REASONS,
    SKILL_AGENT_UNVERIFIED,
    SKILL_BUNDLE_REQUIRED,
    SKILL_POLICY_VIOLATION,
    SkillBundlePolicy,
    SkillConfig,
    SkillRoute,
    claude_version_tested,
    observe_claude_stream,
)

REPO = Path(__file__).resolve().parents[1]


def stream(*events):
    return "\n".join(json.dumps(event) for event in events) + "\n"


def init(*skills):
    return {"type": "system", "subtype": "init", "skills": list(skills)}


RESULT = {"type": "result", "subtype": "success", "result": "done"}


class VersionAllowlistTests(unittest.TestCase):
    def test_only_tested_versions_in_the_exact_cli_format(self):
        self.assertEqual(CLAUDE_SKILL_TESTED_VERSIONS, ("2.1.332",))
        self.assertTrue(claude_version_tested("2.1.332 (Claude Code)"))
        self.assertTrue(claude_version_tested(" 2.1.332 (Claude Code)\n"))
        for line in ("2.1.333 (Claude Code)", "2.1.310 (Claude Code)", "2.1.332", "2.1.332 (Claude Code) beta",
                     "v2.1.332 (Claude Code)", "2.1.3320 (Claude Code)", "", None):
            self.assertFalse(claude_version_tested(line), line)

    def test_reason_codes(self):
        self.assertIn(REASON_CLI_VERSION_UNTESTED, REASON_CODES)
        self.assertEqual(set(SKILL_AGENT_REASONS), {REASON_ENFORCEMENT_UNVERIFIED, REASON_CLI_VERSION_UNTESTED})
        # Codex has no version gate of its own here; its contract is checked by detect.
        self.assertIsNone(CodexAdapter("codex", "Codex", "codex", 1)._skill_version_refusal("anything"))
        claude = ClaudeAdapter("claude", "Claude", "claude", 1)
        self.assertIsNone(claude._skill_version_refusal("2.1.332 (Claude Code)"))
        self.assertEqual(claude._skill_version_refusal("2.2.0 (Claude Code)"), REASON_CLI_VERSION_UNTESTED)


class InitGuardTests(unittest.TestCase):
    def observe(self, output, allowed=CLAUDE_DENIED_SKILLS):
        return observe_claude_stream(output, ("canary-primary",), offered_allowed=allowed)[1]

    def test_tested_cli_offer_passes(self):
        # 2.1.332 with the plugin switched off (Phase 24D.6 live init list).
        observed = self.observe(stream(init("canary-primary", "design", "doctor"), RESULT))
        self.assertEqual(observed["unexpected"], 0)

    def test_new_offered_skill_counts_even_when_not_called(self):
        observed = self.observe(stream(init("canary-primary", "design", "brand-new"), RESULT))
        self.assertEqual(observed["unexpected"], 1)
        observed = self.observe(stream(init({"name": "brand-new"}, 7), RESULT))
        self.assertEqual(observed["unexpected"], 2)

    def test_guard_off_or_without_an_init_list_adds_nothing(self):
        self.assertEqual(self.observe(stream(init("brand-new"), RESULT), allowed=None)["unexpected"], 0)
        self.assertEqual(self.observe(stream({"type": "system", "subtype": "init"}, RESULT))["unexpected"], 0)
        self.assertEqual(self.observe("plain text")["status"], "unparsed")


class ClaudeAdapterGuardTests(AdapterLayout):
    """Claude with the enforcement gate lifted (as a future verified build
    would be): the version allowlist and the init guard still apply."""

    def run_claude(self, capabilities, *, version="2.0.0 (Claude Code)", output=""):
        calls = []

        class Runner:
            def run(self, argv, **kwargs):
                if list(argv)[-1] == "--version":
                    return ExecutionResult(True, "claude", 0, stdout=version)
                calls.append(list(argv))
                return ExecutionResult(True, "claude", 0, stdout=output)

        adapter = self.adapter(Runner())
        access = WorkspaceAccessPolicy.for_workspace(self.project, mutation_required=True)
        which = lambda name, path=None: "/usr/bin/bwrap" if name == "bwrap" else (str(self.bin / name) if name == "claude" else None)  # noqa: E731
        with mock.patch.dict(os.environ, DAEMON, clear=True), mock.patch("shutil.which", side_effect=which):
            return adapter.execute(self.task, self.project, workspace_access=access,
                                   task_capabilities=capabilities), calls

    def test_untested_version_gets_no_skills_and_no_process(self):
        result, calls = self.run_claude(("code.debug",), version="2.1.999 (Claude Code)")
        self.assertEqual(calls, [])
        self.assertEqual(result.error_type, SKILL_AGENT_UNVERIFIED)
        self.assertEqual(result.box_evidence.skill_bundle["reason"], REASON_CLI_VERSION_UNTESTED)
        runs = self.projects / ".virtuoso" / "agent-homes" / "runs"
        self.assertEqual([e for e in os.listdir(runs) if not e.endswith(".lock")] if runs.is_dir() else [], [])

    def test_untested_version_still_runs_tasks_without_skills(self):
        result, calls = self.run_claude(("code.modify",), version="2.1.999 (Claude Code)", output="plain")
        self.assertTrue(result.success, result.stderr)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.box_evidence.skill_bundle["status"], "none_selected")

    def test_offered_unknown_skill_rejects_the_run(self):
        output = stream(init("diagnosing-bugs", "sensor-fusion", *CLAUDE_DENIED_SKILLS, "brand-new"),
                        {"type": "result", "subtype": "success", "result": "SECRET-RESULT"})
        result, _ = self.run_claude(("code.debug",), output=output)
        self.assertEqual(result.error_type, SKILL_POLICY_VIOLATION)
        self.assertEqual(result.box_evidence.skill_use["unexpected"], 1)
        self.assertNotIn("SECRET-RESULT", json.dumps(result.to_dict()))

    def test_expected_offer_is_accepted(self):
        output = stream(init("diagnosing-bugs", "sensor-fusion", "design", "doctor"), RESULT)
        result, _ = self.run_claude(("code.debug",), output=output)
        self.assertTrue(result.success, result.stderr)
        self.assertEqual(result.box_evidence.skill_use["unexpected"], 0)


class ClaudeDefaultRoutingTests(AdapterLayout):
    """Claude Code default with the Codex skill fallback (ADR 0030). Since
    #207 the desktop config/agents.json falls back to Antigravity and turns
    Codex off; the pilot keeps Claude Code -> Codex. These tests keep the
    shipped definitions but route Claude Code -> Codex with Codex on, as the
    pilot does. The production Claude gate is closed here."""

    claude_enforcement_verified = False

    def setUp(self):
        super().setUp()
        codex = self.bin / "codex"
        codex.write_text("#!/bin/sh\nexit 0\n")
        codex.chmod(0o755)

    def registry(self, *, fallback_on=None, skill_policy=None, shipped=False):
        registry = AgentRegistry.from_file(REPO / "config" / "agents.json")
        if not shipped:
            registry = AgentRegistry(
                [replace(d, fallback=["codex"]) if d.key == "claude-code"
                 else replace(d, enabled=True) if d.key == "codex"
                 else d
                 for d in registry.definitions(enabled_only=False)],
                default_agent=registry.default_agent,
            )
        if fallback_on is not None:
            registry = AgentRegistry(
                [replace(d, fallback_on=list(fallback_on)) if d.key == "claude-code" else d
                 for d in registry.definitions(enabled_only=False)],
                default_agent=registry.default_agent,
            )
        registry.use_environment_policy(self.environment_policy())
        registry.use_box_policy(self.box_policy())
        registry.use_skill_policy(skill_policy or self.skill_policy)
        return registry

    def run_task(self, registry, capabilities, *, codex_output=None):
        from virtuoso.core.artifacts import ExecutionContextDelivery
        from virtuoso.core.events import EventDispatcher
        from virtuoso.core.orchestrator import Orchestrator
        from virtuoso.storage.project_store import ProjectStore
        from virtuoso.storage.task_store import TaskStore

        started = []

        class Runner:
            def run(self, argv, **kwargs):
                argv = list(argv)
                name = Path(argv[0]).name
                if argv[1:] == ["--version"]:
                    return ExecutionResult(True, name, 0, stdout="2.1.332 (Claude Code)" if name == "claude"
                                           else "codex-cli 0.172.0")
                if name == "codex" and "--help" in argv:
                    return ExecutionResult(True, "codex", 0, stdout=(
                        "Run Codex non-interactively --cd --ephemeral --ignore-user-config --color --json "
                        "--sandbox read-only workspace-write --ask-for-approval never"))
                if "FROZEN EXECUTION CONTEXT" in argv[-1]:
                    started.append((name, argv))  # the agent runs, not its probes
                if name == "claude":
                    return ExecutionResult(True, "claude", 0, stdout="claude ran")
                return ExecutionResult(True, "codex", 0, stdout=codex_output or stream(
                    {"type": "thread.started", "thread_id": "t"},
                    {"type": "item.completed", "item": {"type": "command_execution",
                     "command": "cat /h/.codex/skills/diagnosing-bugs/SKILL.md",
                     "aggregated_output": "x", "exit_code": 0}},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": "codex done"}}))

        registry.use_process_runner(Runner())
        project = ProjectStore(self.project, allowed_root=self.projects)
        task_store = TaskStore(project)
        task = task_store.create_task("a task", agent="claude-code")

        def context_factory(attempt, run_id, agent_key):
            return ExecutionContextDelivery(1, f"ctx_{attempt}", task.state.id, attempt,
                                            "sha256:test", "sha256:delivery", "# task\n")

        which = lambda name, path=None: "/usr/bin/bwrap" if name == "bwrap" else (str(self.bin / name) if name in ("claude", "codex") else None)  # noqa: E731
        with mock.patch.dict(os.environ, DAEMON, clear=True), mock.patch("shutil.which", side_effect=which), \
                mock.patch.object(CodexAdapter, "sandbox_unusable_roots", ()):
            outcome = Orchestrator(registry, EventDispatcher()).execute_task(
                task_store, task.state.id, "claude-code",
                required_capabilities=capabilities, execution_context_factory=context_factory)
        return outcome, started

    def test_shipped_config_routes_only_the_agent_refusal(self):
        registry = AgentRegistry.from_file(REPO / "config" / "agents.json")
        claude = next(d for d in registry.definitions(enabled_only=False) if d.key == "claude-code")
        self.assertEqual(registry.default_agent, "claude-code")
        self.assertIn(SKILL_AGENT_UNVERIFIED, claude.fallback_on)
        self.assertNotIn(SKILL_POLICY_VIOLATION, claude.fallback_on)
        self.assertNotIn("skill_bundle_unavailable", claude.fallback_on)
        # Desktop policy since #207 (ADR 0035): Antigravity, Codex off.
        self.assertEqual(claude.fallback, ["antigravity"])

    def test_desktop_skill_task_fails_closed_on_antigravity(self):
        # #207: agy has no skill target (ADR 0030 covers Claude and Codex
        # only), so skills are never delivered to it: a skill task that leaves
        # Claude fails closed instead of running without its skills.
        from virtuoso.skill_bundle import SkillBundleError

        with self.assertRaises(SkillBundleError) as refused:
            self.skill_policy.prepare(("code.debug",), "agy")
        self.assertEqual(refused.exception.code, "profile_unsupported")
        outcome, started = self.run_task(self.registry(shipped=True), ("code.debug",))
        self.assertFalse(outcome.success)
        self.assertEqual(started, [])
        self.assertEqual(outcome.attempts[0].error_type, SKILL_AGENT_UNVERIFIED)

    def test_skill_task_moves_to_codex_before_claude_starts(self):
        outcome, started = self.run_task(self.registry(), ("code.debug",))
        self.assertTrue(outcome.success, outcome.result.stderr)
        self.assertEqual([name for name, _ in started], ["codex"])
        first, second = outcome.attempts
        self.assertEqual(first.error_type, SKILL_AGENT_UNVERIFIED)
        self.assertEqual(first.box_evidence.skill_bundle["reason"], REASON_ENFORCEMENT_UNVERIFIED)
        self.assertEqual(second.box_evidence.skill_bundle["delivered"], ["diagnosing-bugs", "sensor-fusion"])
        self.assertEqual(second.box_evidence.skill_use["invoked"], ["diagnosing-bugs"])
        self.assertIn("--json", started[0][1])

    def test_task_without_skills_stays_on_claude(self):
        outcome, started = self.run_task(self.registry(), ("code.modify",))
        self.assertTrue(outcome.success, outcome.result.stderr)
        self.assertEqual([name for name, _ in started], ["claude"])
        self.assertEqual(outcome.result.box_evidence.skill_bundle["status"], "none_selected")
        self.assertNotIn("Skill", started[0][1][started[0][1].index("--tools") + 1])

    def test_without_the_trigger_the_task_fails_closed(self):
        outcome, started = self.run_task(self.registry(fallback_on=["quota", "unavailable"]), ("code.debug",))
        self.assertFalse(outcome.success)
        self.assertEqual(started, [])
        self.assertEqual(outcome.result.error_type, SKILL_AGENT_UNVERIFIED)

    def test_broken_bundle_never_falls_back(self):
        broken = SkillBundlePolicy(SKILL_BUNDLE_REQUIRED, store=self.store, config=SkillConfig(
            "0" * 64, ("diagnosing-bugs",), (SkillRoute("code.debug", "diagnosing-bugs", None),)))
        outcome, started = self.run_task(self.registry(skill_policy=broken), ("code.debug",))
        self.assertFalse(outcome.success)
        self.assertEqual(started, [])
        self.assertEqual(outcome.result.error_type, "skill_bundle_unavailable")
        self.assertEqual(len(outcome.attempts), 1)

    def test_codex_violation_after_fallback_is_rejected_without_further_fallback(self):
        rogue = stream({"type": "item.completed", "item": {"type": "command_execution",
                        "command": "cat /h/.codex/skills/other/SKILL.md", "aggregated_output": "x", "exit_code": 0}},
                       {"type": "item.completed", "item": {"type": "agent_message", "text": "SECRET"}})
        outcome, started = self.run_task(self.registry(), ("code.debug",), codex_output=rogue)
        self.assertFalse(outcome.success)
        self.assertEqual([name for name, _ in started], ["codex"])
        self.assertEqual(outcome.result.error_type, SKILL_POLICY_VIOLATION)
        self.assertEqual(outcome.result.stdout, "")

    def test_bundle_off_keeps_claude_for_every_task(self):
        outcome, started = self.run_task(self.registry(skill_policy=SkillBundlePolicy()), ("code.debug",))
        self.assertTrue(outcome.success, outcome.result.stderr)
        self.assertEqual([name for name, _ in started], ["claude"])
        self.assertIsNone(outcome.result.box_evidence.skill_bundle)


if __name__ == "__main__":
    unittest.main()
