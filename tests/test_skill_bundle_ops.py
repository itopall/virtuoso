"""Skill bundle operations (ADR 0030, Phase 24D.1.1): configuration safety,
activation journal and rollback, preflight, fail-fast start, observed skill
use apart from delivery, fallback and end-to-end records.

Synthetic only: temporary stores and configs, fake agent runners."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_skill_bundle import (
    CAPABILITIES,
    DAEMON,
    AdapterLayout,
    config_payload,
    make_skill,
    make_writable,
)

from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.configuration import ConfigurationError, Settings
from virtuoso.core.models import BoxEvidence, ExecutionResult, WorkspaceAccessPolicy
from virtuoso.skill_bundle import (
    ACTIVATION_JOURNAL,
    SKILL_BUNDLE_REQUIRED,
    SkillBundleError,
    SkillBundlePolicy,
    activate_bundle,
    build_bundle,
    load_skill_config,
    observe_claude_stream,
    preflight,
    read_journal,
    rollback_bundle,
    skill_evidence,
    skill_use,
)

ADMIN = Path(__file__).resolve().parents[1] / "scripts" / "skill_bundle_admin.py"


class OpsCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.root = Path(directory.name).resolve()

        def cleanup():
            make_writable(self.root)
            directory.cleanup()

        self.addCleanup(cleanup)
        self.sources = self.root / "sources"
        self.store = self.root / "projects" / ".virtuoso" / "skill-bundles"
        names = ("diagnosing-bugs", "sensor-fusion", "codebase-design")
        self.skills = {name: make_skill(self.sources, name) for name in names}
        self.bundle_a = build_bundle(self.store, self.skills)
        (self.skills["codebase-design"] / "SKILL.md").write_text("---\nname: codebase-design\n---\nv2\n")
        self.bundle_b = build_bundle(self.store, self.skills)
        self.config_dir = self.root / "etc"
        self.config_dir.mkdir(mode=0o700)
        self.config = self.config_dir / "skills.json"
        self.write_config(self.bundle_a)

    def write_config(self, bundle_id, mode=0o600, **changes):
        self.config.write_text(json.dumps(config_payload(bundle_id, **changes)))
        os.chmod(self.config, mode)

    def active(self):
        return load_skill_config(self.config, capabilities=CAPABILITIES).active_bundle


class ConfigSafetyTests(OpsCase):
    def test_owner_mode_and_link_rules(self):
        self.assertEqual(self.active(), self.bundle_a)
        for mode in (0o620, 0o602, 0o666):
            with self.subTest(mode=oct(mode)):
                os.chmod(self.config, mode)
                with self.assertRaises(SkillBundleError) as caught:
                    self.active()
                self.assertEqual(caught.exception.code, "config_invalid")
        os.chmod(self.config, 0o600)
        link = self.config_dir / "link.json"
        link.symlink_to(self.config)
        with self.assertRaisesRegex(SkillBundleError, "is a link"):
            load_skill_config(link, capabilities=CAPABILITIES)
        os.chmod(self.config_dir, 0o777)
        with self.assertRaisesRegex(SkillBundleError, "directory is writable by others"):
            self.active()
        os.chmod(self.config_dir, 0o700)

    def test_route_errors_carry_the_config_code(self):
        self.write_config(self.bundle_a, allow=["research"], routes=[])
        with self.assertRaises(SkillBundleError) as caught:
            self.active()
        self.assertEqual(caught.exception.code, "config_invalid")


class ActivationTests(OpsCase):
    def test_activate_writes_private_config_and_journal(self):
        entry = activate_bundle(self.config, self.store, self.bundle_b, capabilities=CAPABILITIES,
                                label="upgrade-1", now="2026-11-27T00:00:00+00:00")
        self.assertEqual(self.active(), self.bundle_b)
        self.assertEqual(os.stat(self.config).st_mode & 0o777, 0o600)
        self.assertEqual(entry, {
            "schema_version": 1, "at": "2026-11-27T00:00:00+00:00", "action": "activate",
            "previous": self.bundle_a, "active": self.bundle_b, "uid": os.geteuid(), "label": "upgrade-1",
        })
        self.assertEqual(read_journal(self.store), [entry])
        self.assertEqual(os.stat(self.store / ACTIVATION_JOURNAL).st_mode & 0o777, 0o600)
        self.assertNotIn(str(self.root), (self.store / ACTIVATION_JOURNAL).read_text())

    def test_refused_activations_leave_config_and_journal_unchanged(self):
        before = self.config.read_bytes()
        only_one = build_bundle(self.store, {"diagnosing-bugs": self.skills["diagnosing-bugs"]})
        cases = (
            ("f" * 64, "bundle_missing"),
            (only_one, "skill_not_in_bundle"),
        )
        for bundle_id, code in cases:
            with self.subTest(code), self.assertRaises(SkillBundleError) as caught:
                activate_bundle(self.config, self.store, bundle_id, capabilities=CAPABILITIES)
            self.assertEqual(caught.exception.code, code)
        os.chmod(self.store / self.bundle_b / "skills" / "codebase-design" / "SKILL.md", 0o644)
        with self.assertRaises(SkillBundleError):
            activate_bundle(self.config, self.store, self.bundle_b, capabilities=CAPABILITIES)
        with self.assertRaisesRegex(SkillBundleError, "label"):
            activate_bundle(self.config, self.store, self.bundle_a, capabilities=CAPABILITIES, label="Bad Label!")
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(read_journal(self.store), [])

    def test_rollback_returns_to_the_previous_verified_bundle(self):
        with self.assertRaisesRegex(SkillBundleError, "no earlier bundle"):
            rollback_bundle(self.config, self.store, capabilities=CAPABILITIES)
        activate_bundle(self.config, self.store, self.bundle_b, capabilities=CAPABILITIES)
        entry = rollback_bundle(self.config, self.store, capabilities=CAPABILITIES)
        self.assertEqual((entry["action"], entry["previous"], entry["active"]),
                         ("rollback", self.bundle_b, self.bundle_a))
        self.assertEqual(self.active(), self.bundle_a)
        self.assertEqual([item["action"] for item in read_journal(self.store)], ["activate", "rollback"])

    def test_rollback_target_is_verified_again(self):
        activate_bundle(self.config, self.store, self.bundle_b, capabilities=CAPABILITIES)
        os.chmod(self.store / self.bundle_a / "skills" / "sensor-fusion" / "SKILL.md", 0o644)
        with self.assertRaises(SkillBundleError):
            rollback_bundle(self.config, self.store, capabilities=CAPABILITIES)
        self.assertEqual(self.active(), self.bundle_b)

    def test_journal_link_or_garbage_is_refused(self):
        (self.store / ACTIVATION_JOURNAL).symlink_to(self.config)
        with self.assertRaises(SkillBundleError):
            read_journal(self.store)
        with self.assertRaises(OSError):
            activate_bundle(self.config, self.store, self.bundle_b, capabilities=CAPABILITIES)
        os.unlink(self.store / ACTIVATION_JOURNAL)
        (self.store / ACTIVATION_JOURNAL).write_text("not json\n")
        os.chmod(self.store / ACTIVATION_JOURNAL, 0o600)
        with self.assertRaisesRegex(SkillBundleError, "malformed"):
            read_journal(self.store)


class PreflightTests(OpsCase):
    def run_preflight(self, **changes):
        values = dict(box_required=True, config_path=self.config, store=self.store, capabilities=CAPABILITIES)
        values.update(changes)
        return preflight(SKILL_BUNDLE_REQUIRED, **values)

    def test_off_is_ok(self):
        self.assertTrue(preflight("off", box_required=False, config_path=None, store=None, capabilities=())["ok"])

    def test_ok_journalled_and_unjournalled(self):
        report = self.run_preflight()
        self.assertTrue(report["ok"])
        # The test store lies under /tmp: Codex could not use skills there.
        self.assertEqual(report["warnings"], ["codex_runtime_tmp", "activation_unjournaled"])
        activate_bundle(self.config, self.store, self.bundle_b, capabilities=CAPABILITIES)
        report = self.run_preflight()
        self.assertEqual((report["ok"], report["warnings"]), (True, ["codex_runtime_tmp"]))
        self.assertNotIn(str(self.root), json.dumps(report))

    def test_failures_carry_codes(self):
        report = self.run_preflight(box_required=False)
        self.assertEqual([c["reason"] for c in report["checks"] if not c["ok"]], ["box_required"])
        os.chmod(self.config, 0o664)
        report = self.run_preflight()
        self.assertFalse(report["ok"])
        self.assertIn({"check": "config", "ok": False, "reason": "config_invalid"}, report["checks"])
        os.chmod(self.config, 0o600)
        os.chmod(self.store / self.bundle_a / "manifest.json", 0o644)
        report = self.run_preflight()
        self.assertIn({"check": "bundle", "ok": False, "reason": "bundle_invalid"}, report["checks"])
        os.chmod(self.store / self.bundle_a / "manifest.json", 0o444)
        os.chmod(self.store, 0o777)
        self.assertIn({"check": "store", "ok": False, "reason": "bundle_invalid"}, self.run_preflight()["checks"])
        os.chmod(self.store, 0o700)

    def settings(self, **values):
        base = {
            "VIRTUOSO_PROJECTS_ROOT": str(self.root / "projects"), "VIRTUOSO_AGENT_BOX": "required",
            "VIRTUOSO_AGENT_SKILL_BUNDLE": "required", "VIRTUOSO_AGENT_SKILL_CONFIG": str(self.config),
        }
        base.update(values)
        return Settings.from_environment(base)

    def test_host_preflight_check_and_fail_fast_start(self):
        from virtuoso.bootstrap import _with_agent_environment
        from virtuoso.core.pilot import PilotCheckStatus
        from virtuoso.pilot_operations import _skill_bundle_check

        def registry():
            return AgentRegistry([AgentDefinition("claude", "virtuoso.agents.claude:ClaudeAdapter", "Claude", True, "claude", 60)],
                                 default_agent="claude")

        self.assertEqual(self.settings().agent_skill_bundle_root, self.store)
        self.assertEqual(_skill_bundle_check(self.settings()).status, PilotCheckStatus.WARN)
        built = _with_agent_environment(registry(), self.settings())
        self.assertTrue(built.skill_policy.required)
        activate_bundle(self.config, self.store, self.bundle_b, capabilities=CAPABILITIES)
        journalled = _skill_bundle_check(self.settings())
        self.assertEqual(journalled.status, PilotCheckStatus.WARN)
        self.assertEqual(journalled.details["warnings"], ["codex_runtime_tmp"])
        with mock.patch("virtuoso.skill_bundle.preflight", return_value={"ok": True, "mode": "required", "checks": [], "warnings": []}):
            self.assertEqual(_skill_bundle_check(self.settings()).status, PilotCheckStatus.PASS)
        os.chmod(self.config, 0o666)
        check = _skill_bundle_check(self.settings())
        self.assertEqual(check.status, PilotCheckStatus.FAIL)
        self.assertEqual(check.details["failed"], ["config:config_invalid"])
        with self.assertRaisesRegex(ConfigurationError, "config:config_invalid"):
            _with_agent_environment(registry(), self.settings())
        off = Settings.from_environment({"VIRTUOSO_PROJECTS_ROOT": str(self.root / "projects")})
        self.assertEqual(_skill_bundle_check(off).status, PilotCheckStatus.PASS)
        self.assertFalse(_with_agent_environment(registry(), off).skill_policy.required)


class AdminCliTests(OpsCase):
    def admin(self, *arguments):
        return subprocess.run([sys.executable, "-I", "-B", str(ADMIN), *arguments],
                              capture_output=True, text=True, timeout=60, check=False)

    def test_status_activate_rollback_journal(self):
        common = ["--config", str(self.config), "--store", str(self.store)]
        status = self.admin("status", *common)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["warnings"], ["codex_runtime_tmp", "activation_unjournaled"])
        done = self.admin("activate", *common, "--bundle", self.bundle_b, "--label", "cli")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["active"], self.bundle_b)
        back = self.admin("rollback", *common)
        self.assertEqual(json.loads(back.stdout)["active"], self.bundle_a)
        journal = self.admin("journal", "--store", str(self.store))
        self.assertEqual(len(json.loads(journal.stdout)), 2)
        refused = self.admin("activate", *common, "--bundle", "0" * 64)
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(json.loads(refused.stderr), {"refused": "bundle_missing"})
        for output in (status.stdout, done.stdout, back.stdout, journal.stdout, refused.stderr):
            self.assertNotIn(str(self.root), output)


def stream(*events):
    return "\n".join(json.dumps(event) for event in events) + "\n"


class ObservationTests(unittest.TestCase):
    def test_delivered_and_unexpected_skill_calls(self):
        output = stream(
            {"type": "system", "subtype": "init", "tools": ["Skill"]},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Skill", "input": {"skill": "/diagnosing-bugs"}},
                {"type": "tool_use", "name": "Skill", "input": {"skill": "diagnosing-bugs"}},
                {"type": "tool_use", "name": "Skill", "input": {"command": "rogue"}},
                {"type": "tool_use", "name": "Read", "input": {"file_path": "/x"}},
                {"type": "text", "text": "PRIVATE REASONING TEXT"}]}},
            {"type": "result", "subtype": "success", "result": "final answer"},
        )
        text, observed = observe_claude_stream(output, ("diagnosing-bugs", "sensor-fusion"))
        self.assertEqual(text, "final answer")
        self.assertEqual(observed, skill_use("observed", source="claude-stream-json",
                                             invoked=["diagnosing-bugs"], unexpected=1))
        self.assertNotIn("PRIVATE", json.dumps(observed))

    def test_no_call_no_result_and_unparsed(self):
        text, observed = observe_claude_stream(
            stream({"type": "assistant", "message": {"content": [{"type": "text", "text": "last words"}]}}),
            ("diagnosing-bugs",))
        self.assertEqual((text, observed["status"]), ("last words", "not_observed"))
        text, observed = observe_claude_stream("Error: not logged in\n", ("diagnosing-bugs",))
        self.assertEqual((text, observed["status"]), ("Error: not logged in\n", "unparsed"))

    def test_evidence_validator_keeps_use_apart_and_bounded(self):
        delivery = skill_evidence(SKILL_BUNDLE_REQUIRED, "delivered", bundle_id="b" * 64,
                                  primary="diagnosing-bugs", delivered=["diagnosing-bugs"])
        base = dict(box_mode="required", boxed=True, box_runtime="bwrap", box_network="none",
                    run_home_isolated=True, skill_bundle=delivery)
        good = skill_use("observed", source="claude-stream-json", invoked=["diagnosing-bugs"])
        evidence = BoxEvidence(**base, skill_use=good)
        self.assertEqual(BoxEvidence.from_dict(evidence.to_dict()), evidence)
        for bad in (
            {**good, "invoked": ["sensor-fusion"]},
            {**good, "transcript": "x"},
            {**good, "trust": "verified"},
            {**good, "invoked": []},
            {**good, "unexpected": -1},
            {**good, "source": "codex"},
        ):
            with self.subTest(bad), self.assertRaises(ValueError):
                BoxEvidence(**base, skill_use=bad)


class AdapterObservationTests(AdapterLayout):
    def run_with_output(self, stdout, capabilities, *, skill_policy=None):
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

    def test_claude_streams_and_keeps_only_the_result_text(self):
        output = stream(
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Skill", "input": {"skill": "sensor-fusion"}},
                {"type": "text", "text": "SECRET-TRANSCRIPT-TEXT"}]}},
            {"type": "result", "subtype": "success", "result": "patched the bug"},
        )
        result, calls = self.run_with_output(output, ("code.debug",))
        argv = calls[0]
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", argv)
        self.assertEqual(result.stdout, "patched the bug")
        self.assertEqual(result.box_evidence.skill_bundle["status"], "delivered")
        self.assertEqual(result.box_evidence.skill_use["invoked"], ["sensor-fusion"])
        self.assertNotIn("SECRET-TRANSCRIPT-TEXT", json.dumps(result.to_dict()))

    def test_without_delivered_skills_output_and_evidence_are_unchanged(self):
        result, calls = self.run_with_output("plain text", ("code.modify",))
        self.assertEqual(calls[0][calls[0].index("--output-format") + 1], "text")
        self.assertNotIn("--verbose", calls[0])
        self.assertEqual(result.stdout, "plain text")
        self.assertIsNone(result.box_evidence.skill_use)
        self.assertNotIn("skill_use", result.box_evidence.to_dict())
        result, _ = self.run_with_output("plain text", ("code.debug",), skill_policy=SkillBundlePolicy())
        self.assertIsNone(result.box_evidence.skill_bundle)
        self.assertIsNone(result.box_evidence.skill_use)


class FallbackAndRecordTests(AdapterLayout):
    """Claude hits its quota, the orchestrator falls back to Codex; both
    attempts carry their own skill decision into attempt, run and audit
    records, path-free."""

    def setUp(self):
        super().setUp()
        codex = self.bin / "codex"
        codex.write_text("#!/bin/sh\nexit 0\n")
        codex.chmod(0o755)

    def test_fallback_and_end_to_end_records(self):
        from virtuoso.core.artifacts import ExecutionContextDelivery
        from virtuoso.core.events import TASK_COMPLETED, TASK_FAILED, TASK_STARTED, EventDispatcher
        from virtuoso.core.orchestrator import Orchestrator
        from virtuoso.core.supervisor import DurableRunTracker
        from virtuoso.storage.audit import AuditLogger, read_audit_log
        from virtuoso.storage.project_store import ProjectStore
        from virtuoso.storage.task_store import TaskStore

        seen_argv = []

        class Runner:
            def run(self, argv, **kwargs):
                argv = list(argv)
                name = Path(argv[0]).name
                if name == "claude" and argv[1:] == ["--version"]:
                    return ExecutionResult(True, "claude", 0, stdout="2.0.0 (Claude Code)")
                if name == "codex" and argv[1:] == ["--version"]:
                    return ExecutionResult(True, "codex", 0, stdout="codex-cli 0.172.0")
                if name == "codex" and "--help" in argv:
                    return ExecutionResult(True, "codex", 0, stdout=(
                        "Run Codex non-interactively --cd --ephemeral --ignore-user-config --color --json "
                        "--sandbox read-only workspace-write --ask-for-approval never"))
                if "FROZEN EXECUTION CONTEXT" in argv[-1]:
                    seen_argv.append(argv)  # the agent runs, not codex's own probes
                if name == "claude":
                    return ExecutionResult(True, "claude", 0, stdout=stream(
                        {"type": "result", "subtype": "error", "result": "You've hit your session limit"}))
                return ExecutionResult(True, "codex", 0, stdout=stream(
                    {"type": "thread.started", "thread_id": "t"},
                    {"type": "item.completed", "item": {"type": "command_execution",
                     "command": "bash -lc 'cat /h/.codex/skills/diagnosing-bugs/SKILL.md'",
                     "aggregated_output": "SECRET-COMMAND-OUTPUT", "exit_code": 0}},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": "codex done"}},
                    {"type": "turn.completed", "usage": {}}))

        debug = (AgentTaskCapability.CODE_DEBUG, AgentTaskCapability.CODE_MODIFY)
        registry = AgentRegistry([
            AgentDefinition("claude", "virtuoso.agents.claude:ClaudeAdapter", "Claude", True, "claude", 60,
                            fallback=["codex"], fallback_on=["quota"], capabilities=debug),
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
        dispatcher = EventDispatcher()
        AuditLogger(project.log_path, project.project_name).subscribe(
            dispatcher, (TASK_STARTED, TASK_COMPLETED, TASK_FAILED))
        orchestrator = Orchestrator(registry, dispatcher, run_tracker=DurableRunTracker(supervisor_id="sup_test"))

        def context_factory(attempt, run_id, agent_key):
            return ExecutionContextDelivery(1, f"ctx_{attempt}", task.state.id, attempt,
                                            "sha256:test", "sha256:delivery", "# task\n")

        which = lambda name, path=None: "/usr/bin/bwrap" if name == "bwrap" else (str(self.bin / name) if name in ("claude", "codex") else None)  # noqa: E731
        from virtuoso.agents.codex import CodexAdapter

        # The test tree lies under /tmp, where real Codex could not use
        # skills (covered by CodexRuntimeTests); the fake one can.
        with mock.patch.dict(os.environ, DAEMON, clear=True), mock.patch("shutil.which", side_effect=which), \
                mock.patch.object(CodexAdapter, "sandbox_unusable_roots", ()):
            outcome = orchestrator.execute_task(
                task_store, task.state.id, "claude",
                required_capabilities=("code.debug",), execution_context_factory=context_factory,
            )

        self.assertTrue(outcome.success, outcome)
        self.assertEqual([Path(argv[0]).name for argv in seen_argv], ["claude", "codex"])
        first, second = task_store.get_attempt(task.state.id, 1), task_store.get_attempt(task.state.id, 2)
        self.assertEqual(first["error_type"], "quota")
        self.assertIn("--json", seen_argv[1])
        self.assertEqual(second["stdout"], "codex done")
        self.assertEqual(second["box_evidence"]["skill_use"]["invoked"], ["diagnosing-bugs"])
        self.assertEqual(second["box_evidence"]["skill_use"]["source"], "codex-json")
        for attempt, use_status in ((first, "not_observed"), (second, "observed")):
            delivery = attempt["box_evidence"]["skill_bundle"]
            self.assertEqual((delivery["status"], delivery["primary"], delivery["helper"]),
                             ("delivered", "diagnosing-bugs", "sensor-fusion"))
            self.assertEqual(attempt["box_evidence"]["skill_use"]["status"], use_status)
        self.assertTrue(first["box_evidence"]["skill_bundle"]["skill_tool"])
        self.assertFalse(second["box_evidence"]["skill_bundle"]["skill_tool"])
        runs = list(task_store.iter_runs(task.state.id))
        self.assertEqual([run.state.box_evidence["skill_bundle"]["status"] for run in runs], ["delivered", "delivered"])
        events = [e for e in read_audit_log(project.log_path, project=project.project_name)
                  if e.get("task_id") == task.state.id]
        completed = [e for e in events if e.get("event") == "task.completed"]
        self.assertEqual(completed[-1]["payload"]["box_evidence"]["skill_bundle"]["delivered"],
                         ["diagnosing-bugs", "sensor-fusion"])
        # Skill evidence is path-free wherever it is stored (argv and the
        # workspace policy are pre-existing record fields, not checked here).
        evidence = [first["box_evidence"], second["box_evidence"], [run.state.box_evidence for run in runs],
                    [e["payload"].get("box_evidence") for e in events]]
        encoded = json.dumps(evidence)
        self.assertNotIn("SECRET-COMMAND-OUTPUT", json.dumps([first, second]))
        for forbidden in (str(self.root), "sk-ant", "SECRET", "session limit"):
            self.assertNotIn(forbidden, encoded)


class CodexRuntimeTests(AdapterLayout):
    """Codex with skills: fail closed where its own sandbox cannot run
    commands (home under /tmp), JSON events otherwise, detect contract."""

    def setUp(self):
        super().setUp()
        codex = self.bin / "codex"
        codex.write_text("#!/bin/sh\nexit 0\n")
        codex.chmod(0o755)

    def codex_runner(self, *, json_help=True):
        calls = []

        class Runner:
            def run(self, argv, **kwargs):
                argv = list(argv)
                if argv[1:] == ["--version"]:
                    return ExecutionResult(True, "codex", 0, stdout="codex-cli 0.172.0")
                if "--help" in argv:
                    return ExecutionResult(True, "codex", 0, stdout=(
                        "Run Codex non-interactively --cd --ephemeral --ignore-user-config --color "
                        + ("--json " if json_help else "")
                        + "--sandbox read-only workspace-write --ask-for-approval never"))
                if "task.md" in argv[-1]:
                    calls.append(argv)
                return ExecutionResult(True, "codex", 0, stdout=stream(
                    {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}))

        return Runner(), calls

    def run_codex(self, runner, capabilities, *, skill_policy=None, roots=None):
        from virtuoso.agents.codex import CodexAdapter

        adapter = CodexAdapter("codex", "Codex", "codex", 20, process_runner=runner,
                               environment_policy=self.environment_policy(), box_policy=self.box_policy(),
                               skill_policy=skill_policy or self.skill_policy)
        access = WorkspaceAccessPolicy.for_workspace(self.project, mutation_required=False)
        which = lambda name, path=None: "/usr/bin/bwrap" if name == "bwrap" else (str(self.bin / name) if name == "codex" else None)  # noqa: E731
        patches = [mock.patch.dict(os.environ, DAEMON, clear=True), mock.patch("shutil.which", side_effect=which)]
        if roots is not None:
            patches.append(mock.patch.object(CodexAdapter, "sandbox_unusable_roots", roots))
        with patches[0], patches[1], (patches[2] if len(patches) > 2 else mock.patch.dict({})):
            return adapter.execute(self.task, self.project, workspace_access=access, task_capabilities=capabilities)

    def test_skill_run_under_tmp_is_refused_before_start(self):
        runner, calls = self.codex_runner()
        result = self.run_codex(runner, ("code.debug",))
        self.assertEqual(calls, [])
        self.assertEqual(result.error_type, "skill_bundle_unavailable")
        self.assertEqual(result.box_evidence.skill_bundle["reason"], "runtime_unsupported")

    def test_zero_skill_and_off_runs_are_not_refused_or_changed(self):
        runner, calls = self.codex_runner()
        result = self.run_codex(runner, ("code.modify",))
        self.assertTrue(result.success, result.stderr)
        self.assertNotIn("--json", calls[0])
        runner, calls = self.codex_runner(json_help=False)
        result = self.run_codex(runner, ("code.debug",), skill_policy=SkillBundlePolicy())
        self.assertTrue(result.success, result.stderr)
        self.assertNotIn("--json", calls[0])
        self.assertIsNone(result.box_evidence.skill_bundle)

    def test_skill_run_outside_tmp_uses_json_events(self):
        runner, calls = self.codex_runner()
        result = self.run_codex(runner, ("code.debug",), roots=())
        self.assertTrue(result.success, result.stderr)
        self.assertIn("--json", calls[0])
        self.assertEqual(result.stdout, "ok")
        self.assertEqual(result.box_evidence.skill_use["status"], "not_observed")

    def test_required_bundle_needs_the_json_contract(self):
        runner, calls = self.codex_runner(json_help=False)
        result = self.run_codex(runner, ("code.modify",), roots=())
        self.assertEqual(result.error_type, "unsupported")
        self.assertEqual(calls, [])


class CodexObservationTests(unittest.TestCase):
    def test_skill_reads_are_counted_and_nothing_else_is_kept(self):
        from virtuoso.skill_bundle import observe_codex_json

        output = stream(
            {"type": "thread.started", "thread_id": "t"},
            {"type": "item.completed", "item": {"type": "reasoning", "text": "PRIVATE REASONING"}},
            {"type": "item.completed", "item": {"type": "command_execution",
             "command": "sed -n 1,200p /home/run/.codex/skills/diagnosing-bugs/SKILL.md", "aggregated_output": "SKILL BODY"}},
            {"type": "item.completed", "item": {"type": "command_execution",
             "command": "cat .agents/skills/diagnosing-bugs/SKILL.md && cat /x/skills/rogue-skill/SKILL.md"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "final"}},
        )
        text, observed = observe_codex_json(output, ("diagnosing-bugs",))
        self.assertEqual(text, "final")
        self.assertEqual(observed, skill_use("observed", source="codex-json", invoked=["diagnosing-bugs"], unexpected=1))
        for private in ("PRIVATE", "SKILL BODY", "sed -n"):
            self.assertNotIn(private, json.dumps(observed))
        text, observed = observe_codex_json("plain error\n", ("diagnosing-bugs",))
        self.assertEqual((text, observed["status"]), ("plain error\n", "unparsed"))
        text, observed = observe_codex_json(stream({"type": "turn.completed"}), ("diagnosing-bugs",))
        self.assertEqual((text, observed["status"]), ("", "not_observed"))


if __name__ == "__main__":
    unittest.main()
