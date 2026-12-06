"""Antigravity offline integration: same task management as Codex/Claude Code.

Model-free and Antigravity-free. No real ``agy`` binary, Antigravity service,
quota/entitlement endpoint or model is ever called. The only "Antigravity" is
``FAKE_AGY`` below: a test-only Python script installed as ``agy`` in a
temporary directory. It implements exactly the argv contract that
``AntigravityAdapter`` already pins for ``agy`` 1.5.25 (see
docs/pilot/ANTIGRAVITY_OFFLINE_INTEGRATION.md). Its stdout/stderr text, exit
codes and failure modes are fake fixtures chosen by these tests; they are NOT
evidence of real Antigravity CLI behaviour.

The fake is spawned through the real ``ProcessRunner`` (real ``Popen``, real
``env -i`` allowlist, real timeout/cancel process-group handling), routed by the
real ``AgentRouter`` and executed by the real ``CoordinationService`` in an
isolated git worktree, so everything except the vendor binary is production
code.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fakes import ScriptAdapter
from virtuoso.agents.antigravity import AntigravityAdapter
from virtuoso.agents.base import AGENT_TOOL_DENIED, AgentCapability, BaseAgentAdapter
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.environment import CREDENTIAL_VARIABLES, AgentEnvironmentPolicy
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.models import TaskStatus, WorkspaceAccessPolicy
from virtuoso.core.routing import AgentRouter, RoutingRequest
from virtuoso.core.task_service import CoordinationService
from virtuoso.process import ProcessControl, ProcessRunner
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.vcs.worktree import GitWorktreeManager

FAKE_ANTHROPIC = "sk-ant-FAKE-agy-offline-0000"
FAKE_OPENAI = "sk-FAKE-agy-offline-1111"
FAKE_GEMINI = "FAKE-agy-offline-gemini-2222"
FAKE_GOOGLE = "FAKE-agy-offline-google-3333"
FAKE_SECRETS = (FAKE_ANTHROPIC, FAKE_OPENAI, FAKE_GEMINI, FAKE_GOOGLE)

# Operator configures credentials for Claude and Codex only here. Antigravity's
# credential kind carries only AGY_HOME (a login directory, #207); with none
# configured it must get no credential variable at all.
CREDENTIALS = (
    ("claude", ("ANTHROPIC_API_KEY",)),
    ("codex", ("OPENAI_API_KEY",)),
)
BASE_EXPECTED = ("PATH", "HOME", "LANG", "TMPDIR")
MUTATION = ["code.modify", "test.write"]

# Test-only fake. Mode/version come from sidecar files next to the script
# because the allowlisted agent environment cannot carry test switches.
FAKE_AGY = r'''#!{python} -I
import json, os, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
def sidecar(name, default):
    path = HERE / name
    return path.read_text().strip() if path.exists() else default

args = sys.argv[1:]
with (HERE / "agy.calls.jsonl").open("a") as log:
    log.write(json.dumps({{"argv": args, "cwd": os.getcwd(), "env": dict(os.environ)}}) + "\n")
version = sidecar("agy.version", "1.5.25")
if args == ["--version"]:
    print(version); sys.exit(0)
if args == ["--help"]:
    print("FAKE agy help\n--mode accept-edits plan\n--print\n--sandbox\n--output-format")
    sys.exit(0)
# Like agy 1.5.25: --print takes the next argument as the prompt and refuses
# a flag there (#207).
if "--print" in args:
    value = args[args.index("--print") + 1:args.index("--print") + 2]
    if not value or value[0].startswith("--"):
        print("Error: --print took a flag as its prompt", file=sys.stderr); sys.exit(2)
prefix_ok = (
    args[:3] == ["--output-format", "text", "--sandbox"]
    and args[3] == "--mode" and args[4] in ("plan", "accept-edits")
    and args[5] == "--print"
    and (len(args) == 7 or (len(args) == 8 and args[7] == "--version"))
)
if not prefix_ok:
    print("FAKE agy: unexpected argv", file=sys.stderr); sys.exit(2)
if args[-1] == "--version":
    print(version); sys.exit(0)
mode = sidecar("agy.mode", "success")
if mode == "success":
    if args[4] == "accept-edits":
        Path("agy_output.py").write_text("VALUE = 42\n")
    print("FAKE agy completed in " + args[4]); sys.exit(0)
if mode == "fail":
    print("FAKE agy simulated failure", file=sys.stderr); sys.exit(3)
if mode == "quota":
    print("FAKE agy: rate limit reached", file=sys.stderr); sys.exit(1)
if mode == "denied":
    # The exact stderr agy 1.5.25 printed in the box (#207), exit 0.
    print('jetski: no output produced — a tool required the "command" permission '
          'that headless mode cannot prompt for, so it was auto-denied.', file=sys.stderr)
    sys.exit(0)
if mode == "denied-quoted":
    # The phrase only inside the agent's own answer: not a denial.
    if args[4] == "accept-edits":
        Path("agy_output.py").write_text("VALUE = 42\n")
    print("The CLI may print 'jetski: no output produced' when a tool is denied.")
    sys.exit(0)
if mode == "silent-noop":
    print("FAKE agy completed"); sys.exit(0)
if mode == "hang":
    time.sleep(60); sys.exit(0)
print("FAKE agy unknown mode", file=sys.stderr); sys.exit(4)
'''


class FakeAgy:
    """A temporary ``agy`` install plus a daemon environment that can find it."""

    def __init__(self, root: Path):
        self.bin = Path(root) / "bin"
        self.bin.mkdir(parents=True)
        self.home = Path(root) / "home"
        self.home.mkdir()
        self.path = self.bin / "agy"
        self.path.write_text(FAKE_AGY.format(python=sys.executable))
        self.path.chmod(0o700)

    def set(self, *, mode=None, version=None):
        if mode is not None:
            (self.bin / "agy.mode").write_text(mode)
        if version is not None:
            (self.bin / "agy.version").write_text(version)

    def remove(self):
        self.path.unlink()

    def calls(self):
        log = self.bin / "agy.calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def executions(self):
        return [item for item in self.calls() if item["argv"][-1] not in ("--version", "--help")]

    def daemon_environment(self):
        # /usr/bin and /bin are needed for git in the daemon; the agent itself
        # only ever searches self.bin (see policy()). /usr/local/bin and user
        # bin directories are excluded because hosts may have a real agy there.
        return {
            "PATH": os.pathsep.join([str(self.bin), "/usr/bin", "/bin"]),
            "HOME": str(self.home),
            "LANG": "C.UTF-8",
            "TMPDIR": tempfile.gettempdir(),
            # Hostile daemon state that must never reach Antigravity.
            "SSH_AUTH_SOCK": "/run/user/1000/ssh-agent.sock",
            "DISPLAY": ":0",
            "ANTHROPIC_API_KEY": FAKE_ANTHROPIC,
            "OPENAI_API_KEY": FAKE_OPENAI,
            "GEMINI_API_KEY": FAKE_GEMINI,
            "GOOGLE_API_KEY": FAKE_GOOGLE,
            "VIRTUOSO_WEB_PRINCIPAL": "operator:pilot",
        }


_ACTIVE_BIN = None


def policy():
    """Allowlist policy whose agent PATH is only the fake bin directory.

    The operator PATH override guarantees discovery can never resolve a real
    ``agy`` installed elsewhere on the host, even after the fake is removed.
    """
    if _ACTIVE_BIN is None:
        raise AssertionError("fake agy is not installed for this test")
    return AgentEnvironmentPolicy(credentials=CREDENTIALS, path=str(_ACTIVE_BIN))


def adapter(timeout=20):
    return AntigravityAdapter(
        "antigravity", "Antigravity", "agy", timeout,
        process_runner=ProcessRunner(),
        environment_policy=policy(),
    )


def definition(key, **overrides):
    values = {
        "key": key,
        "adapter_path": "tests.fakes:FakeAdapter",
        "display_name": key,
        "enabled": True,
        "executable": key,
        "timeout_seconds": 20,
        "capabilities": (AgentTaskCapability.CODE_MODIFY, AgentTaskCapability.TEST_WRITE),
    }
    values.update(overrides)
    return AgentDefinition(**values)


class StubAgent(BaseAgentAdapter):
    """Stands in for Claude/Codex in routing-only tests; never spawns."""

    bounded_workspace_write_supported = True

    def __init__(self, key, available=True):
        super().__init__(key, key, key, 1)
        self.available = available
        self.detect_calls = 0

    def detect(self):
        self.detect_calls += 1
        return AgentCapability(self.available, self.key, "stub", self.available)

    def build_command(self, executable, prompt, project_path, workspace_access):
        raise AssertionError("stub agents never execute")


class FakeAgyTestCase(unittest.TestCase):
    def setUp(self):
        global _ACTIVE_BIN
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.agy = FakeAgy(self.root)
        _ACTIVE_BIN = self.agy.bin
        self.addCleanup(self._clear_active_bin)
        # Hard guard: no real agy may be resolvable from either PATH.
        for search in (str(self.agy.bin), self.agy.daemon_environment()["PATH"]):
            found = shutil.which("agy", path=search)
            if found is not None and Path(found).parent != self.agy.bin:
                raise AssertionError(f"Real agy reachable from test PATH: {found}")
        patcher = mock.patch.dict(os.environ, self.agy.daemon_environment(), clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _clear_active_bin():
        global _ACTIVE_BIN
        _ACTIVE_BIN = None

    def tearDown(self):
        self.temporary.cleanup()

    def assert_allowlisted(self, env):
        expected = {name: os.environ[name] for name in BASE_EXPECTED}
        expected["PATH"] = str(self.agy.bin)
        # The only additions: agy's fixed switches (#207), never a secret.
        expected["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
        expected["PYTHONDONTWRITEBYTECODE"] = "1"
        self.assertEqual(env, expected)


class AdapterContractTests(FakeAgyTestCase):
    """Discovery, argv contract and result parsing against the fake binary."""

    def task(self):
        project = self.root / "project"
        project.mkdir()
        (project / "task.md").write_text("# offline task\n")
        return project / "task.md", project

    def test_discovery_supported_with_pinned_contract(self):
        capability = adapter().detect()
        self.assertTrue(capability.available, capability.reason)
        self.assertTrue(capability.supported, capability.reason)
        self.assertEqual(capability.version, "1.5.25")
        self.assertEqual(capability.executable, str(self.agy.path))
        probes = [item["argv"] for item in self.agy.calls()]
        self.assertIn(["--version"], probes)
        self.assertIn(["--help"], probes)
        for mode in ("plan", "accept-edits"):
            self.assertIn(
                ["--output-format", "text", "--sandbox", "--mode", mode,
                 "--print", "parser contract probe", "--version"],
                probes,
            )

    def test_missing_binary_is_unavailable_without_any_spawn(self):
        self.agy.remove()
        capability = adapter().detect()
        self.assertFalse(capability.available)
        self.assertFalse(capability.supported)
        self.assertIn("Executable not found: agy", capability.reason)
        self.assertEqual(self.agy.calls(), [])

    def test_unknown_version_is_unsupported_and_never_executes(self):
        self.agy.set(version="1.2.0")
        capability = adapter().detect()
        self.assertTrue(capability.available)
        self.assertFalse(capability.supported)
        task, project = self.task()
        result = adapter().execute(task, project)
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "unsupported")
        self.assertEqual(self.agy.executions(), [])

    def test_probes_and_execution_get_allowlist_only_and_no_credentials(self):
        task, project = self.task()
        result = adapter().execute(task, project)
        self.assertTrue(result.success, result.stderr)
        calls = self.agy.calls()
        self.assertTrue(calls)
        for call in calls:
            self.assert_allowlisted(call["env"])
        blob = json.dumps(result.to_dict())
        for secret in FAKE_SECRETS:
            self.assertNotIn(secret, blob)

    def test_read_only_execution_uses_plan_mode_in_exact_workspace(self):
        task, project = self.task()
        result = adapter().execute(task, project)
        self.assertTrue(result.success, result.stderr)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.agent, "antigravity")
        self.assertIn("FAKE agy completed in plan", result.stdout)
        self.assertTrue(result.process_success)
        self.assertFalse(result.workspace_access.policy.mutation_required)
        [call] = self.agy.executions()
        self.assertEqual(call["argv"][3:5], ["--mode", "plan"])
        self.assertEqual(call["argv"][5], "--print")
        self.assertEqual(Path(call["cwd"]).resolve(), project.resolve())
        self.assertFalse((project / "agy_output.py").exists())

    def test_mutation_execution_uses_accept_edits_and_writes_only_cwd(self):
        task, project = self.task()
        access = WorkspaceAccessPolicy.for_workspace(project.resolve(), mutation_required=True)
        result = adapter().execute(task, project, workspace_access=access)
        self.assertTrue(result.success, result.stderr)
        [call] = self.agy.executions()
        self.assertEqual(call["argv"][3:5], ["--mode", "accept-edits"])
        self.assertNotIn("--add-dir", call["argv"])
        self.assertNotIn("--dangerously-skip-permissions", call["argv"])
        self.assertEqual((project / "agy_output.py").read_text(), "VALUE = 42\n")

    def test_nonzero_exit_is_failure_with_stderr(self):
        self.agy.set(mode="fail")
        task, project = self.task()
        result = adapter().execute(task, project)
        self.assertFalse(result.success)
        self.assertEqual(result.exit_code, 3)
        self.assertEqual(result.error_type, "nonzero_exit")
        self.assertIn("FAKE agy simulated failure", result.stderr)

    def test_quota_marker_is_classified_as_quota(self):
        self.agy.set(mode="quota")
        task, project = self.task()
        result = adapter().execute(task, project)
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "quota")

    def test_denied_tool_with_exit_zero_fails_for_read_only_and_mutation(self):
        # #207: agy exits 0 after a headless permission denial and did nothing.
        self.agy.set(mode="denied")
        task, project = self.task()  # the denied fake writes nothing: shared
        for mutation_required in (False, True):
            with self.subTest(mutation_required=mutation_required):
                access = WorkspaceAccessPolicy.for_workspace(
                    project.resolve(), mutation_required=mutation_required)
                result = adapter().execute(task, project, workspace_access=access)
                self.assertFalse(result.success)
                self.assertEqual(result.error_type, AGENT_TOOL_DENIED)
                self.assertEqual(result.exit_code, 0)
                self.assertTrue(result.process_success)
                self.assertIn("auto-denied", result.stderr)

    def test_the_denial_phrase_in_the_answer_is_not_a_denial(self):
        self.agy.set(mode="denied-quoted")
        task, project = self.task()
        result = adapter().execute(task, project)
        self.assertTrue(result.success, result.stderr)
        self.assertIsNone(result.error_type)

    def test_timeout_kills_the_fake_and_reports_timeout(self):
        self.agy.set(mode="hang")
        task, project = self.task()
        started = time.monotonic()
        result = adapter(timeout=1.5).execute(task, project)
        self.assertLess(time.monotonic() - started, 30)
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "timeout")

    def test_cancellation_stops_the_fake_and_reports_cancelled(self):
        self.agy.set(mode="hang")
        task, project = self.task()
        control = ProcessControl(
            is_cancel_requested=lambda: True, cancel_grace_seconds=1, heartbeat_seconds=0.1,
        )
        started = time.monotonic()
        result = adapter().execute(task, project, control=control)
        self.assertLess(time.monotonic() - started, 30)
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "cancelled")

    def test_missing_home_fails_closed_before_any_spawn(self):
        del os.environ["HOME"]
        task, project = self.task()
        result = adapter().execute(task, project)
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "agent_environment_invalid")
        self.assertEqual(self.agy.calls(), [])


class RoutingTests(FakeAgyTestCase):
    """Antigravity participates in the same capability router as Claude/Codex."""

    def registry(self, *, codex_available=True, antigravity_priority=90):
        definitions = [
            definition("claude-code", priority=60),
            definition("codex", priority=50),
            definition("antigravity", priority=antigravity_priority),
        ]
        registry = AgentRegistry(definitions, default_agent="claude-code")
        registry.register_instance(definitions[0], StubAgent("claude-code"))
        registry.register_instance(definitions[1], StubAgent("codex", codex_available))
        registry.register_instance(definitions[2], adapter())
        return registry

    def request(self, agent):
        return RoutingRequest(
            task_id="task", project="demo", requested_agent=agent,
            required_capabilities=(AgentTaskCapability.CODE_MODIFY,),
        )

    def test_available_antigravity_wins_automatic_routing_on_score(self):
        decision = AgentRouter(self.registry()).route(self.request("auto"), attempt=1)
        self.assertEqual(decision.selected_agent, "antigravity")

    def test_unavailable_antigravity_is_skipped_for_other_eligible_agents(self):
        self.agy.remove()
        decision = AgentRouter(self.registry()).route(self.request("auto"), attempt=1)
        self.assertEqual(decision.selected_agent, "claude-code")
        candidate = next(i for i in decision.candidate_scores if i.agent == "antigravity")
        self.assertFalse(candidate.eligible)
        self.assertEqual(candidate.reason, "unavailable")

    def test_unsupported_contract_is_skipped_with_explicit_reason(self):
        self.agy.set(version="9.9.9")
        decision = AgentRouter(self.registry()).route(self.request("auto"), attempt=1)
        self.assertEqual(decision.selected_agent, "claude-code")
        candidate = next(i for i in decision.candidate_scores if i.agent == "antigravity")
        self.assertEqual(candidate.reason, "unsupported")

    def test_explicit_unavailable_antigravity_selects_nothing(self):
        self.agy.remove()
        decision = AgentRouter(self.registry()).route(self.request("antigravity"), attempt=1)
        self.assertIsNone(decision.selected_agent)
        self.assertFalse(decision.succeeded)
        self.assertEqual(decision.reason, "requested agent antigravity is unavailable")


class TaskManagementEndToEndTests(FakeAgyTestCase):
    """CoordinationService -> router -> orchestrator -> adapter -> fake agy."""

    def setUp(self):
        super().setUp()
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        path = self.project.project_path
        (path / ".gitignore").write_text(".ai/\n")
        (path / "source.txt").write_text("canonical\n")
        for argv in (
            ["init"], ["config", "user.name", "Virtuoso Test"],
            ["config", "user.email", "virtuoso@example.invalid"],
            ["add", ".gitignore", "source.txt"], ["commit", "-m", "initial"],
        ):
            subprocess.run(["git", *argv], cwd=path, check=True, capture_output=True)
        self.manager = GitWorktreeManager(
            self.projects, self.projects / ".virtuoso" / "worktrees"
        )
        self.codex = ScriptAdapter(
            "codex", "open('codex_output.py', 'w').write('VALUE = 7\\n')"
        )

    def service(self, *, antigravity_fallback=(), fallback_on=(), max_retries=0):
        agy_definition = definition(
            "antigravity", priority=90,
            fallback=list(antigravity_fallback), fallback_on=list(fallback_on),
        )
        codex_definition = definition("codex", priority=50)
        registry = AgentRegistry([codex_definition, agy_definition], default_agent="codex")
        registry.register_instance(codex_definition, self.codex)
        registry.register_instance(agy_definition, adapter())
        return CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
            workspace_mode="worktree",
            workspace_manager=self.manager,
            event_outbox_retry_seconds=0,
            max_retries=max_retries,
        )

    def submit(self, service, agent):
        return service.submit_task(
            "Create agy_output.py.", project_name="demo", agent=agent,
            required_capabilities=MUTATION,
        ).task_id

    def assert_canonical_untouched(self):
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=self.project.project_path,
            check=True, capture_output=True, text=True,
        ).stdout
        self.assertEqual(status, "")

    def test_explicit_antigravity_task_succeeds_in_isolated_worktree(self):
        service = self.service()
        task_id = self.submit(service, "antigravity")
        outcome = service.execute_task("demo", task_id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        self.assertEqual(outcome.completed_by, "antigravity")
        details = service.get_task("demo", task_id)
        self.assertEqual(details.state.status, TaskStatus.SUCCEEDED)
        self.assertEqual(details.routings[-1].selected_agent, "antigravity")
        self.assertEqual(details.workspaces[-1].changed_files, ["agy_output.py"])
        [call] = self.agy.executions()
        workspace = self.manager.workspace_path(details.workspaces[-1]).resolve()
        self.assertEqual(Path(call["cwd"]).resolve(), workspace)
        self.assertEqual(call["argv"][4], "accept-edits")
        self.assert_allowlisted(call["env"])
        self.assertIn("FAKE agy completed", outcome.result.stdout)
        attempts, issues = TaskStore(self.project).scan_attempts(task_id)
        self.assertFalse(issues)
        self.assertEqual([item["agent"] for item in attempts], ["antigravity"])
        self.assert_canonical_untouched()

    def test_automatic_routing_dispatches_to_antigravity_when_best(self):
        service = self.service()
        task_id = self.submit(service, "auto")
        outcome = service.execute_task("demo", task_id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        self.assertEqual(outcome.completed_by, "antigravity")

    def test_automatic_routing_uses_codex_when_antigravity_unavailable(self):
        self.agy.remove()
        service = self.service()
        task_id = self.submit(service, "auto")
        outcome = service.execute_task("demo", task_id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        self.assertEqual(outcome.completed_by, "codex")
        details = service.get_task("demo", task_id)
        self.assertEqual(details.workspaces[-1].changed_files, ["codex_output.py"])
        self.assert_canonical_untouched()

    def test_explicit_unavailable_antigravity_blocks_task_without_spawn(self):
        self.agy.remove()
        service = self.service()
        task_id = self.submit(service, "antigravity")
        outcome = service.execute_task("demo", task_id)
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.result.error_type, "no_eligible_agent")
        self.assertIn("antigravity is unavailable", outcome.result.stderr)
        state = service.get_task("demo", task_id).state
        self.assertEqual(state.status, TaskStatus.BLOCKED)
        self.assertEqual(self.agy.calls(), [])
        self.assert_canonical_untouched()

    def test_quota_falls_back_to_codex_when_configured(self):
        self.agy.set(mode="quota")
        service = self.service(antigravity_fallback=["codex"], fallback_on=["quota"])
        task_id = self.submit(service, "antigravity")
        outcome = service.execute_task("demo", task_id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        self.assertEqual(outcome.completed_by, "codex")
        self.assertEqual(
            [(item.agent, item.error_type) for item in outcome.attempts],
            [("antigravity", "quota"), ("codex", None)],
        )

    def test_failure_without_fallback_fails_task_explicitly(self):
        self.agy.set(mode="fail")
        service = self.service()
        task_id = self.submit(service, "antigravity")
        outcome = service.execute_task("demo", task_id)
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.result.error_type, "nonzero_exit")
        self.assertEqual(service.get_task("demo", task_id).state.status, TaskStatus.FAILED)
        self.assert_canonical_untouched()

    def test_denied_tool_fails_task_without_retry(self):
        self.agy.set(mode="denied")
        service = self.service(max_retries=1)
        task_id = self.submit(service, "antigravity")
        outcome = service.execute_task("demo", task_id)
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.result.error_type, AGENT_TOOL_DENIED)
        self.assertEqual(service.get_task("demo", task_id).state.status, TaskStatus.FAILED)
        self.assertEqual(len(self.agy.executions()), 1)
        self.assert_canonical_untouched()

    def test_exit_zero_without_required_changes_is_not_silent_success(self):
        self.agy.set(mode="silent-noop")
        service = self.service()
        task_id = self.submit(service, "antigravity")
        outcome = service.execute_task("demo", task_id)
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.result.error_type, "no_required_changes")
        self.assertEqual(service.get_task("demo", task_id).state.status, TaskStatus.FAILED)

    def test_timeout_is_failed_and_schedulable_for_automatic_retry(self):
        self.agy.set(mode="hang")
        service = self.service(max_retries=1)
        service.agent_registry.get("antigravity").timeout_seconds = 1.5
        task_id = self.submit(service, "antigravity")
        outcome = service.execute_task("demo", task_id)
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.result.error_type, "timeout")
        self.assertTrue(service.schedule_automatic_retry("demo", task_id, "timeout"))
        self.assertEqual(
            service.get_task("demo", task_id).state.status, TaskStatus.RETRY_WAIT
        )

    def test_manual_retry_after_failure_succeeds_on_second_attempt(self):
        self.agy.set(mode="fail")
        service = self.service()
        task_id = self.submit(service, "antigravity")
        self.assertFalse(service.execute_task("demo", task_id).success)
        service.retry_task("demo", task_id)
        self.agy.set(mode="success")
        outcome = service.execute_task("demo", task_id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        details = service.get_task("demo", task_id)
        self.assertEqual(details.state.status, TaskStatus.SUCCEEDED)
        self.assertEqual(details.state.retry_count, 1)
        self.assertEqual(len(self.agy.executions()), 2)
        self.assert_canonical_untouched()


class ShippedPolicyTests(unittest.TestCase):
    """Shipped config: the pilot keeps Antigravity off; the desktop policy
    enables it exactly as decided in #207 / ADR 0035."""

    ROOT = Path(__file__).resolve().parents[1] / "config"

    def test_pilot_keeps_antigravity_disabled_and_out_of_fallbacks(self):
        agents = json.loads((self.ROOT / "agents.pilot.example.json").read_text())["agents"]
        self.assertFalse(agents["antigravity"]["enabled"])
        self.assertEqual(agents["antigravity"]["capabilities"], [])
        for values in agents.values():
            self.assertNotIn("antigravity", values.get("fallback", []))

    def test_desktop_enables_antigravity_without_shell_as_claude_fallback_only(self):
        agents = json.loads((self.ROOT / "agents.json").read_text())["agents"]
        antigravity = agents["antigravity"]
        self.assertTrue(antigravity["enabled"])
        self.assertNotIn("shell.execute", antigravity["capabilities"])
        self.assertIn("research.perform", antigravity["capabilities"])
        self.assertEqual(antigravity["fallback"], [])
        falling_back = sorted(k for k, v in agents.items() if "antigravity" in v.get("fallback", []))
        self.assertEqual(falling_back, ["claude-code"])
        self.assertFalse(agents["codex"]["enabled"])

    def test_antigravity_credential_kind_carries_only_its_login_home(self):
        # #207: agy has no secret variable; its only credential name is
        # AGY_HOME, the directory of a file login, and no other kind gets it.
        self.assertEqual(AntigravityAdapter.credential_kind, "agy")
        self.assertEqual(CREDENTIAL_VARIABLES["agy"], ("AGY_HOME",))
        for kind, names in CREDENTIAL_VARIABLES.items():
            if kind != "agy":
                self.assertNotIn("AGY_HOME", names)
        policy = AgentEnvironmentPolicy(credentials=(("agy", ("AGY_HOME",)),))
        source = {"PATH": "/usr/bin", "HOME": "/home/operator", "LANG": "C.UTF-8",
                  "AGY_HOME": "/srv/agy-home", "OPENAI_API_KEY": FAKE_OPENAI}
        agy = policy.build_for_agent("agy", include_credentials=True, source=source)
        assert agy is not None
        self.assertEqual(agy["AGY_HOME"], "/srv/agy-home")
        self.assertNotIn("OPENAI_API_KEY", agy)
        codex = policy.build_for_agent("codex", include_credentials=True, source=source)
        assert codex is not None
        self.assertNotIn("AGY_HOME", codex)


if __name__ == "__main__":
    unittest.main()
