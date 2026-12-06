import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fakes import FakeAdapter, installed_agy
from virtuoso.agents.antigravity import AntigravityAdapter
from virtuoso.agents.base import AgentCapability, BaseAgentAdapter
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.claude import ClaudeAdapter
from virtuoso.agents.codex import CodexAdapter
from virtuoso.agents.registry import (
    AgentDefinition,
    AgentRegistry,
    default_agent_config_path,
)
from virtuoso.core.artifacts import ExecutionContextDelivery
from virtuoso.core.models import ExecutionResult, WorkspaceAccessPolicy
from virtuoso.core.orchestrator import Orchestrator
from virtuoso.core.routing import AgentRouter, RoutingRequest
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore


def use_stub_executables(testcase, *names):
    """Put inert stubs for ``names`` on a test-only PATH.

    Contract-probe tests drive a fake process runner, but ``detect()`` still
    resolves the executable name with ``shutil.which``. Without this, those
    tests depend on whether the real CLI happens to be installed on the host.
    The stubs are never executed: they exit non-zero if anything runs them.
    """
    directory = tempfile.TemporaryDirectory()
    testcase.addCleanup(directory.cleanup)
    for name in names:
        stub = Path(directory.name) / name
        stub.write_text("#!/bin/sh\nexit 97\n", encoding="utf-8")
        stub.chmod(0o755)
    patcher = mock.patch.dict(os.environ, {"PATH": directory.name})
    patcher.start()
    testcase.addCleanup(patcher.stop)


class UnsupportedWriteAdapter(BaseAgentAdapter):
    def detect(self):
        return AgentCapability(True, "readonly", "1", True)

    def build_command(self, executable, prompt, project_path, workspace_access):
        raise AssertionError("unsupported write adapter must not start a process")


class CodexContractRunner:
    def __init__(self, *, version="codex-cli 0.147.0", omit_root_token=None):
        self.version = version
        self.omit_root_token = omit_root_token
        self.calls = []

    def run(self, argv, **kwargs):
        arguments = list(argv)
        self.calls.append((arguments, kwargs))
        if arguments[-1] == "--help":
            output = (
                "Run Codex non-interactively\n"
                "--sandbox read-only workspace-write\n"
                "--ask-for-approval never\n"
                "--cd --ephemeral --ignore-user-config --color\n"
            )
            if self.omit_root_token and arguments[1:] == ["--help"]:
                output = output.replace(self.omit_root_token, "")
            return ExecutionResult(True, "codex", 0, stdout=output)
        if arguments[1:] == ["--version"]:
            return ExecutionResult(True, "codex", 0, stdout=self.version)
        if arguments[-1] == "--version":
            valid = (
                arguments[1:3] in (
                    ["--sandbox", "read-only"],
                    ["--sandbox", "workspace-write"],
                )
                and arguments[3:5] == ["--ask-for-approval", "never"]
                and "exec" in arguments
                and "--approve-for-me" not in arguments
            )
            return ExecutionResult(
                valid,
                "codex",
                0 if valid else 2,
                stdout="codex-cli-exec 0.147.0" if valid else "",
                stderr="" if valid else "invalid contract",
                error_type=None if valid else "nonzero_exit",
            )
        raise AssertionError(f"Unexpected Codex contract probe: {arguments}")


class AntigravityContractRunner:
    def __init__(self, *, version="1.5.25", omit_help_token=None):
        self.version = version
        self.omit_help_token = omit_help_token
        self.calls = []

    def run(self, argv, **kwargs):
        arguments = list(argv)
        self.calls.append((arguments, kwargs))
        if arguments[1:] == ["--version"]:
            return ExecutionResult(True, "antigravity", 0, stdout=self.version)
        if arguments[1:] == ["--help"]:
            output = (
                "--add-dir Add a directory to the workspace\n"
                "--mode accept-edits plan\n"
                "--print Run non-interactively\n"
                "--sandbox Enable terminal restrictions\n"
            )
            if self.omit_help_token:
                output = output.replace(self.omit_help_token, "")
            return ExecutionResult(True, "antigravity", 0, stdout=output)
        if arguments[-1] == "--version":
            # agy 1.5.25: --print takes the next argument as the prompt and
            # refuses a flag there (#207).
            valid = (
                arguments[1:4] == ["--output-format", "text", "--sandbox"]
                and arguments[4] == "--mode"
                and arguments[5] in {"plan", "accept-edits"}
                and arguments[6] == "--print"
                and len(arguments) == 9
                and not arguments[7].startswith("--")
                and "--add-dir" not in arguments
                and "--dangerously-skip-permissions" not in arguments
            )
            return ExecutionResult(
                valid,
                "antigravity",
                0 if valid else 2,
                stdout=self.version if valid else "",
                stderr="" if valid else "invalid contract",
                error_type=None if valid else "nonzero_exit",
            )
        return ExecutionResult(True, "antigravity", 0, stdout="completed")


class CodexFailureRunner(CodexContractRunner):
    """Passes the 0.147 contract probes, then fails the exec call."""

    def __init__(self, *, stdout="", stderr=""):
        super().__init__()
        self.stdout = stdout
        self.stderr = stderr

    def run(self, argv, **kwargs):
        arguments = list(argv)
        if arguments[-1] in ("--help", "--version"):
            return super().run(argv, **kwargs)
        self.calls.append((arguments, kwargs))
        return ExecutionResult(
            False,
            "codex",
            1,
            stdout=self.stdout,
            stderr=self.stderr,
            error_type="nonzero_exit",
        )


class ClaudeFailureRunner:
    def __init__(self, *, stdout="", stderr=""):
        self.stdout = stdout
        self.stderr = stderr

    def run(self, argv, **kwargs):
        if list(argv)[1:] == ["--version"]:
            return ExecutionResult(
                True, "claude-code", 0, stdout="2.1.63 (Claude Code)"
            )
        return ExecutionResult(
            False,
            "claude-code",
            1,
            stdout=self.stdout,
            stderr=self.stderr,
            error_type="nonzero_exit",
        )


class AgentTests(unittest.TestCase):
    def _claude_failure(self, *, stdout="", stderr=""):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        project = Path(temporary.name).resolve()
        task = project / "task.md"
        task.write_text("Modify code.\n", encoding="utf-8")
        adapter = ClaudeAdapter(
            "claude-code",
            "Claude Code",
            sys.executable,
            1,
            process_runner=ClaudeFailureRunner(stdout=stdout, stderr=stderr),
        )
        return adapter.execute(
            task,
            project,
            workspace_access=WorkspaceAccessPolicy.for_workspace(
                project, mutation_required=True
            ),
        )

    def test_claude_session_limit_is_quota_from_stdout_or_stderr(self):
        message = (
            "You've hit your session limit · resets 12am (Europe/Istanbul)\n"
        )

        for channel in ("stdout", "stderr"):
            with self.subTest(channel=channel):
                result = self._claude_failure(**{channel: message})
                self.assertFalse(result.success)
                self.assertEqual(result.exit_code, 1)
                self.assertEqual(result.error_type, "quota")
                self.assertEqual(getattr(result, channel), message)

    def test_claude_preserves_existing_quota_markers_and_ordinary_failures(self):
        cases = (
            ({"stdout": "Rate limit exceeded"}, "quota"),
            ({"stderr": "Account quota exhausted"}, "quota"),
            ({"stdout": "Compilation failed"}, "nonzero_exit"),
        )

        for streams, expected in cases:
            with self.subTest(streams=streams):
                result = self._claude_failure(**streams)
                self.assertFalse(result.success)
                self.assertEqual(result.error_type, expected)

    def _codex_failure(self, *, stdout="", stderr=""):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        project = Path(temporary.name).resolve()
        task = project / "task.md"
        task.write_text("Modify code.\n", encoding="utf-8")
        adapter = CodexAdapter(
            "codex",
            "Codex",
            sys.executable,
            1,
            process_runner=CodexFailureRunner(stdout=stdout, stderr=stderr),
        )
        return adapter.execute(
            task,
            project,
            workspace_access=WorkspaceAccessPolicy.for_workspace(
                project, mutation_required=True
            ),
        )

    def test_codex_usage_limit_is_quota_from_stdout_or_stderr(self):
        # Wording observed from codex-cli 0.147.0 in the M3 pilot (issue #13).
        message = (
            "ERROR: You've hit your usage limit. Upgrade to Pro "
            "(https://chatgpt.com/explore/pro), visit "
            "https://chatgpt.com/codex/settings/usage to purchase more "
            "credits or try again at 5:15 PM.\n"
        )

        for channel in ("stdout", "stderr"):
            with self.subTest(channel=channel):
                result = self._codex_failure(**{channel: message})
                self.assertFalse(result.success)
                self.assertEqual(result.exit_code, 1)
                self.assertEqual(result.error_type, "quota")

    def test_codex_quota_markers_do_not_match_echoed_prompt_text(self):
        cases = (
            ({"stderr": "Account quota exhausted"}, "quota"),
            ({"stdout": "Rate limit exceeded"}, "quota"),
            # codex echoes the prompt to stderr; a task that merely talks
            # about usage limits must not be classified as quota.
            (
                {"stderr": "Task: add a per-user usage limit endpoint.\n"
                           "Compilation failed"},
                "nonzero_exit",
            ),
        )

        for streams, expected in cases:
            with self.subTest(streams=streams):
                result = self._codex_failure(**streams)
                self.assertFalse(result.success)
                self.assertEqual(result.error_type, expected)

    def test_claude_session_limit_falls_back_to_antigravity(self):
        # The desktop policy's Claude Code fallback is Antigravity (#207). It is
        # replaced by a fake: a test must never reach a real agy on PATH.
        config = Path(__file__).resolve().parents[1] / "config" / "agents.json"
        registry = AgentRegistry.from_file(config)
        definitions = {
            item.key: item for item in registry.definitions(enabled_only=False)
        }
        registry.register_instance(
            definitions["claude-code"],
            ClaudeAdapter(
                "claude-code",
                "Claude Code",
                sys.executable,
                1,
                process_runner=ClaudeFailureRunner(
                    stdout=(
                        "You've hit your session limit · resets 12am "
                        "(Europe/Istanbul)\n"
                    )
                ),
            ),
        )
        registry.register_instance(
            definitions["antigravity"],
            FakeAdapter(
                "antigravity", [ExecutionResult(True, "antigravity", 0, stdout="done")]
            ),
        )

        with tempfile.TemporaryDirectory() as directory:
            project = ProjectStore.from_name(Path(directory), "demo")
            tasks = TaskStore(project)
            task = tasks.create_task("work", agent="claude-code")
            outcome = Orchestrator(registry).execute_task(
                tasks,
                task.state.id,
                "claude-code",
                required_capabilities=["code.modify"],
                execution_context_factory=lambda attempt, run_id, agent: (
                    ExecutionContextDelivery(
                        1,
                        f"context-{attempt}-{agent}",
                        task.state.id,
                        attempt,
                        "sha256:content",
                        "sha256:delivery",
                        "Frozen test context.\n",
                    )
                ),
            )

        self.assertTrue(outcome.success, outcome)
        self.assertEqual(outcome.completed_by, "antigravity")
        self.assertEqual(
            [(item.agent, item.error_type) for item in outcome.attempts],
            [("claude-code", "quota"), ("antigravity", None)],
        )

    def test_default_registry_is_config_driven(self):
        # Desktop policy (#207, ADR 0035): Antigravity on with writing and
        # research but no shell.execute, Claude Code falls back to it, Codex off.
        registry = AgentRegistry.from_file(default_agent_config_path())
        self.assertEqual(registry.keys(), ["claude-code", "antigravity"])
        definitions = {
            item.key: item for item in registry.definitions(enabled_only=False)
        }
        antigravity = definitions["antigravity"]
        self.assertTrue(antigravity.enabled)
        self.assertNotIn("shell.execute", antigravity.capabilities)
        for capability in ("code.modify", "test.write", "research.perform"):
            self.assertIn(capability, antigravity.capabilities)
        self.assertEqual(definitions["claude-code"].fallback, ["antigravity"])
        self.assertFalse(definitions["codex"].enabled)
        self.assertIsInstance(registry.get("antigravity"), AntigravityAdapter)

    def test_desktop_policy_differs_from_pilot_only_where_planned(self):
        # The pilot keeps Antigravity off and Claude Code -> Codex; the desktop
        # policy changes exactly Antigravity, Claude Code's fallback and Codex.
        root = Path(__file__).resolve().parents[1]
        default = AgentRegistry.from_file(root / "config" / "agents.json")
        pilot = AgentRegistry.from_file(
            root / "config" / "agents.pilot.example.json"
        )

        def matrix(registry, key):
            item = next(
                item for item in registry.definitions(enabled_only=False) if item.key == key
            )
            # Executables differ by design (the pilot pins /opt paths).
            return (item.enabled, item.capabilities, item.fallback,
                    item.fallback_on, item.priority)

        pilot_antigravity = matrix(pilot, "antigravity")
        self.assertFalse(pilot_antigravity[0])
        self.assertEqual(pilot_antigravity[1], ())
        self.assertEqual(matrix(pilot, "claude-code")[2], ["codex"])
        desktop_claude, pilot_claude = matrix(default, "claude-code"), matrix(pilot, "claude-code")
        self.assertEqual(desktop_claude[2], ["antigravity"])
        self.assertEqual(desktop_claude[:2] + desktop_claude[3:], pilot_claude[:2] + pilot_claude[3:])
        desktop_codex, pilot_codex = matrix(default, "codex"), matrix(pilot, "codex")
        self.assertFalse(desktop_codex[0])
        self.assertEqual(desktop_codex[1:], pilot_codex[1:])
        self.assertEqual(matrix(default, "antigravity")[3:], pilot_antigravity[3:])

    def test_commands_match_verified_noninteractive_help(self):
        claude = ClaudeAdapter("claude-code", "Claude", "claude", 1)
        agy = AntigravityAdapter("antigravity", "Agy", "agy", 1)
        codex = CodexAdapter("codex", "Codex", "codex", 1)
        write_access = WorkspaceAccessPolicy.for_workspace(
            Path("/project"), mutation_required=True
        )
        self.assertEqual(
            claude.build_command(
                "claude", "work", Path("/project"), write_access
            ),
            [
                "claude",
                "--print",
                "--output-format",
                "text",
                "--no-session-persistence",
                "--permission-mode",
                "acceptEdits",
                "--tools",
                "Read,Glob,Grep,Edit,Write,Bash",
                "--allowedTools",
                "Read,Glob,Grep,Edit,Write,Bash",
                "--",
                "work",
            ],
        )
        self.assertEqual(
            agy.build_command("agy", "work", Path("/project"), write_access),
            [
                "agy",
                "--output-format",
                "text",
                "--sandbox",
                "--mode",
                "accept-edits",
                "--print",
                "work",
            ],
        )
        self.assertEqual(
            codex.build_command("codex", "work", Path("/project"), write_access),
            [
                "codex",
                "--sandbox",
                "workspace-write",
                "--ask-for-approval",
                "never",
                "--cd",
                "/project",
                "exec",
                "--ephemeral",
                "--ignore-user-config",
                "--color",
                "never",
                "work",
            ],
        )
        for argv in (
            claude.build_command("claude", "work", Path("/project"), write_access),
            agy.build_command("agy", "work", Path("/project"), write_access),
            codex.build_command("codex", "work", Path("/project"), write_access),
        ):
            self.assertNotIn("--dangerously-skip-permissions", argv)
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
            self.assertNotIn("--add-dir", argv)
            self.assertNotIn("--approve-for-me", argv)
            self.assertFalse(any("/home/" in item for item in argv))

    def test_codex_0147_contract_probe_accepts_bounded_noninteractive_modes(self):
        use_stub_executables(self, "codex")
        runner = CodexContractRunner()
        adapter = CodexAdapter(
            "codex", "Codex", "codex", 1, process_runner=runner
        )

        capability = adapter.detect()

        self.assertTrue(capability.supported, capability.reason)
        parser_calls = [
            argv for argv, _kwargs in runner.calls
            if argv[-1] == "--version" and len(argv) > 2
        ]
        self.assertEqual(len(parser_calls), 2)
        self.assertEqual(
            {argv[argv.index("--sandbox") + 1] for argv in parser_calls},
            {"read-only", "workspace-write"},
        )
        for argv in parser_calls:
            self.assertEqual(
                argv[argv.index("--ask-for-approval") + 1], "never"
            )
            self.assertLess(argv.index("--ask-for-approval"), argv.index("exec"))
            self.assertNotIn("--approve-for-me", argv)

    def test_codex_contract_probe_fails_closed_for_ambiguous_or_missing_contract(self):
        use_stub_executables(self, "codex")
        ambiguous = CodexAdapter(
            "codex",
            "Codex",
            "codex",
            1,
            process_runner=CodexContractRunner(
                version="codex-cli 0.147.0 unexpected"
            ),
        ).detect()
        incomplete = CodexAdapter(
            "codex",
            "Codex",
            "codex",
            1,
            process_runner=CodexContractRunner(omit_root_token="--ask-for-approval"),
        ).detect()

        self.assertFalse(ambiguous.supported)
        self.assertIn("ambiguous", ambiguous.reason)
        self.assertFalse(incomplete.supported)
        self.assertIn("contract", incomplete.reason)

    def test_installed_codex_0147_parser_accepts_generated_contract(self):
        executable = Path("/opt/virtuoso/runtime/codex/bin/codex.js")
        if not executable.is_file():
            self.skipTest("Pinned pilot Codex runtime is not installed")
        adapter = CodexAdapter("codex", "Codex", str(executable), 1)

        capability = adapter.detect()

        self.assertEqual(capability.version, "codex-cli 0.147.0")
        self.assertTrue(capability.supported, capability.reason)
        workspace = Path.cwd().resolve()
        for mutation_required in (False, True):
            access = WorkspaceAccessPolicy.for_workspace(
                workspace, mutation_required=mutation_required
            )
            argv = adapter.build_command(
                str(executable), "contract prompt", workspace, access
            )
            argv[-1] = "--version"
            parsed = adapter.process_runner.run(
                argv,
                actor="codex-contract-regression",
                cwd=workspace,
                timeout_seconds=10,
            )
            self.assertTrue(parsed.success, parsed.stderr)
            self.assertIn("codex-cli-exec 0.147.0", parsed.stdout)

    def test_antigravity_1112_contract_probe_accepts_bounded_headless_modes(self):
        use_stub_executables(self, "agy")
        runner = AntigravityContractRunner()
        adapter = AntigravityAdapter(
            "antigravity", "Antigravity", "agy", 1, process_runner=runner
        )

        capability = adapter.detect()

        self.assertTrue(capability.supported, capability.reason)
        parser_calls = [
            argv for argv, _kwargs in runner.calls
            if argv[-1] == "--version" and len(argv) > 2
        ]
        self.assertEqual(len(parser_calls), 2)
        self.assertEqual(
            {argv[argv.index("--mode") + 1] for argv in parser_calls},
            {"plan", "accept-edits"},
        )
        for argv in parser_calls:
            self.assertIn("--print", argv)
            self.assertIn("--sandbox", argv)
            self.assertNotIn("--add-dir", argv)
            self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_antigravity_contract_probe_fails_closed_for_unknown_or_incomplete_contract(
        self,
    ):
        use_stub_executables(self, "agy")
        unknown = AntigravityAdapter(
            "antigravity",
            "Antigravity",
            "agy",
            1,
            process_runner=AntigravityContractRunner(version="1.1.12"),
        ).detect()
        incomplete = AntigravityAdapter(
            "antigravity",
            "Antigravity",
            "agy",
            1,
            process_runner=AntigravityContractRunner(omit_help_token="--sandbox"),
        ).detect()

        self.assertFalse(unknown.supported)
        self.assertIn("ambiguous", unknown.reason)
        self.assertFalse(incomplete.supported)
        self.assertIn("contract", incomplete.reason)

    def test_installed_antigravity_parser_accepts_generated_contract(self):
        executable = installed_agy("1.5.25")
        if executable is None:
            self.skipTest("No installed agy at the pinned version 1.5.25")
        adapter = AntigravityAdapter(
            "antigravity", "Antigravity", str(executable), 1
        )

        capability = adapter.detect()

        self.assertEqual(capability.version, "1.5.25")
        self.assertTrue(capability.supported, capability.reason)
        workspace = Path.cwd().resolve()
        for mutation_required in (False, True):
            access = WorkspaceAccessPolicy.for_workspace(
                workspace, mutation_required=mutation_required
            )
            argv = adapter.build_command(
                str(executable), "contract prompt", workspace, access
            )
            argv[-1] = "--version"
            parsed = adapter.process_runner.run(
                argv,
                actor="antigravity-contract-regression",
                cwd=workspace,
                timeout_seconds=10,
            )
            self.assertTrue(parsed.success, parsed.stderr)
            self.assertEqual(parsed.stdout.strip(), "1.5.25")

    def test_claude_variadic_tool_options_cannot_consume_markdown_prompt(self):
        root = Path("/project")
        access = WorkspaceAccessPolicy.for_workspace(root, mutation_required=True)
        prompt = (
            "**Project:** pilot-project\n"
            "**Required capabilities:** code.modify, test.write\n"
            "Create calculator.py."
        )
        argv = ClaudeAdapter(
            "claude-code", "Claude", "claude", 1
        ).build_command("claude", prompt, root, access)

        boundary = argv.index("--")
        allowed_tools = argv.index("--allowedTools")
        self.assertEqual(
            argv[allowed_tools + 1 : boundary],
            ["Read,Glob,Grep,Edit,Write,Bash"],
        )
        self.assertEqual(argv[boundary + 1 :], [prompt])
        self.assertEqual(argv[-1], prompt)
        self.assertIn("**Project:**", argv[-1])
        self.assertIn("**Required capabilities:**", argv[-1])

    def test_read_only_policy_does_not_grant_write_permission(self):
        root = Path("/project")
        access = WorkspaceAccessPolicy.for_workspace(root, mutation_required=False)
        claude = ClaudeAdapter("claude", "Claude", "claude", 1)
        codex = CodexAdapter("codex", "Codex", "codex", 1)
        agy = AntigravityAdapter("agy", "Agy", "agy", 1)

        claude_argv = claude.build_command("claude", "inspect", root, access)
        codex_argv = codex.build_command("codex", "inspect", root, access)
        agy_argv = agy.build_command("agy", "inspect", root, access)

        self.assertIn("plan", claude_argv)
        self.assertNotIn("Edit", claude_argv)
        claude_boundary = claude_argv.index("--")
        claude_allowed = claude_argv.index("--allowedTools")
        self.assertEqual(
            claude_argv[claude_allowed + 1 : claude_boundary],
            ["Read,Glob,Grep"],
        )
        self.assertEqual(claude_argv[claude_boundary + 1 :], ["inspect"])
        self.assertIn("read-only", codex_argv)
        self.assertEqual(
            codex_argv[codex_argv.index("--ask-for-approval") + 1], "never"
        )
        self.assertNotIn("--approve-for-me", codex_argv)
        self.assertIn("plan", agy_argv)
        self.assertNotIn("accept-edits", agy_argv)
        self.assertNotIn("--add-dir", agy_argv)

    def test_codex_and_antigravity_deliver_markdown_prompt_as_one_argument(self):
        root = Path("/project")
        access = WorkspaceAccessPolicy.for_workspace(root, mutation_required=True)
        prompt = (
            "**Project:** pilot-project\n"
            "**Required capabilities:** code.modify, test.write\n"
            "Create calculator.py."
        )
        codex = CodexAdapter("codex", "Codex", "codex", 1)
        antigravity = AntigravityAdapter("agy", "Agy", "agy", 1)

        codex_argv = codex.build_command("codex", prompt, root, access)
        antigravity_argv = antigravity.build_command("agy", prompt, root, access)

        self.assertEqual(codex_argv[-1], prompt)
        self.assertEqual(antigravity_argv[-1], prompt)
        self.assertEqual(codex_argv[codex_argv.index("--cd") + 1], "/project")
        self.assertEqual(codex_argv.count(prompt), 1)
        self.assertEqual(antigravity_argv.count(prompt), 1)
        # #207: agy 1.5.25's --print takes the prompt as its value.
        self.assertEqual(antigravity_argv[antigravity_argv.index("--print") + 1], prompt)
        self.assertNotIn("--add-dir", antigravity_argv)

    def test_antigravity_rejects_a_workspace_binding_mismatch(self):
        access = WorkspaceAccessPolicy.for_workspace(
            Path("/worktrees/task-1"), mutation_required=True
        )
        adapter = AntigravityAdapter("agy", "Agy", "agy", 1)

        with self.assertRaisesRegex(ValueError, "exact execution root"):
            adapter.build_command(
                "agy", "work", Path("/canonical/project"), access
            )

    def test_antigravity_read_only_execution_binds_exact_cwd(self):
        use_stub_executables(self, "agy")
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            task = project / "task.md"
            task.write_text("Inspect only.\n", encoding="utf-8")
            runner = AntigravityContractRunner()
            adapter = AntigravityAdapter(
                "antigravity",
                "Antigravity",
                "agy",
                1,
                process_runner=runner,
            )
            policy = WorkspaceAccessPolicy.for_workspace(
                project, mutation_required=False
            )

            result = adapter.execute(task, project, workspace_access=policy)

            self.assertTrue(result.success, result.stderr)
            execution_calls = [
                (argv, options)
                for argv, options in runner.calls
                if argv[-1] != "--version"
                and argv[1:] not in (["--version"], ["--help"])
            ]
            self.assertEqual(len(execution_calls), 1)
            argv, options = execution_calls[0]
            self.assertEqual(options["cwd"], project)
            self.assertNotIn("--add-dir", argv)
            self.assertEqual(argv[argv.index("--mode") + 1], "plan")
            self.assertEqual(policy.write_roots, ())

    def test_workspace_access_policy_rejects_any_write_root_outside_worktree(self):
        from virtuoso.core.models import (
            InteractiveApprovalMode,
            WorkspaceAccessMode,
        )

        with self.assertRaisesRegex(ValueError, "exact execution root"):
            WorkspaceAccessPolicy(
                schema_version=1,
                read_root="/worktrees/attempt-4",
                write_roots=("/var/lib/virtuoso/projects",),
                mutation_required=True,
                access_mode=WorkspaceAccessMode.WORKSPACE_WRITE,
                interactive_approval_mode=InteractiveApprovalMode.NEVER,
            )

    def test_unsupported_bounded_write_fails_typed_before_process_start(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            task = project / "task.md"
            task.write_text("modify code", encoding="utf-8")
            adapter = UnsupportedWriteAdapter(
                "readonly", "Read only", "must-not-run", 1
            )
            policy = WorkspaceAccessPolicy.for_workspace(
                project, mutation_required=True
            )

            result = adapter.execute(task, project, workspace_access=policy)

            self.assertFalse(result.success)
            self.assertEqual(result.error_type, "workspace_write_unavailable")
            self.assertFalse(result.workspace_access.adapter_accepted)
            self.assertEqual(
                result.workspace_access.policy.write_roots, (str(project),)
            )

    def test_registry_does_not_offer_read_only_adapter_for_code_modify(self):
        definition = AgentDefinition(
            key="readonly",
            adapter_path="tests.test_agents:UnsupportedWriteAdapter",
            display_name="Read only",
            enabled=True,
            executable="readonly",
            timeout_seconds=1,
            capabilities=(AgentTaskCapability.CODE_MODIFY,),
        )
        registry = AgentRegistry([definition], default_agent="readonly")
        registry.register_instance(
            definition,
            UnsupportedWriteAdapter("readonly", "Read only", "readonly", 1),
        )

        self.assertFalse(
            registry.supports("readonly", (AgentTaskCapability.CODE_MODIFY,))
        )

        decision = AgentRouter(registry).route(
            RoutingRequest(
                task_id="task-1",
                project="demo",
                requested_agent="auto",
                required_capabilities=(AgentTaskCapability.CODE_MODIFY,),
            ),
            attempt=1,
        )
        self.assertFalse(decision.succeeded)
        self.assertEqual(
            decision.candidate_scores[0].reason, "workspace_write_unavailable"
        )

    def test_unavailable_cli_does_not_raise(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            task = project / "task.md"
            task.write_text("work", encoding="utf-8")
            adapter = ClaudeAdapter(
                "missing", "Missing", "virtuoso-missing-executable", 1
            )
            result = adapter.execute(task, project)
            self.assertEqual(result.error_type, "unavailable")

    def test_task_outside_project_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            outside = root / "outside.md"
            outside.write_text("secret", encoding="utf-8")
            adapter = ClaudeAdapter("claude", "Claude", "claude", 1)
            result = adapter.execute(outside, project)
            self.assertEqual(result.error_type, "invalid_task_path")

    def test_project_relative_task_path_is_resolved_from_project(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            task = project / ".ai" / "tasks" / "legacy.md"
            task.parent.mkdir(parents=True)
            task.write_text("work", encoding="utf-8")
            adapter = ClaudeAdapter(
                "missing", "Missing", "virtuoso-missing-executable", 1
            )
            result = adapter.execute(Path(".ai/tasks/legacy.md"), project)
            self.assertEqual(result.error_type, "unavailable")


if __name__ == "__main__":
    unittest.main()
