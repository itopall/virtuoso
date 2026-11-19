"""Tests for VIRTUOSO_CODEX_BOXED_NETWORK and Codex boxed execution (#46)."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from virtuoso.agent_box import (
    AGENT_BOX_OFF,
    AGENT_BOX_REQUIRED,
    AgentBoxPolicy,
    BoxAvailability,
)
from virtuoso.agents.codex import CodexAdapter
from virtuoso.agents.environment import AgentEnvironmentPolicy
from virtuoso.configuration import ConfigurationError, Settings
from virtuoso.core.models import ExecutionResult, WorkspaceAccessPolicy


class _RecordingCodexRunner:
    """Fake ProcessRunner for CodexAdapter without any live model calls."""

    def __init__(self, *, reject_boxed_network_probe: bool = False) -> None:
        self.reject_boxed_network_probe = reject_boxed_network_probe
        self.calls = []
        self.exec_calls = []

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
            return ExecutionResult(True, "codex", 0, stdout=output)
        if arguments[1:] == ["--version"]:
            return ExecutionResult(True, "codex", 0, stdout="codex-cli 0.147.0")
        if arguments[-1] == "--version":
            has_boxed_net = (
                "-c" in arguments
                and "sandbox_workspace_write.network_access=true" in arguments
            )
            if has_boxed_net and self.reject_boxed_network_probe:
                return ExecutionResult(
                    False,
                    "codex",
                    2,
                    stderr="unknown config key",
                    error_type="nonzero_exit",
                )
            return ExecutionResult(True, "codex", 0, stdout="codex-cli-exec 0.147.0")
        self.exec_calls.append((arguments, kwargs))
        return ExecutionResult(True, "codex", 0, stdout="ok")


def _install_stub_executable(testcase: unittest.TestCase, name: str) -> str:
    directory = tempfile.TemporaryDirectory()
    testcase.addCleanup(directory.cleanup)
    stub = Path(directory.name) / name
    stub.write_text("#!/bin/sh\nexit 97\n", encoding="utf-8")
    stub.chmod(0o755)
    return directory.name


class CodexBoxedNetworkSettingsTests(unittest.TestCase):
    def _settings(self, **extra: str) -> Settings:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {
            "VIRTUOSO_REPOSITORY_ROOT": tmp.name,
            "VIRTUOSO_PROJECTS_ROOT": tmp.name,
            **extra,
        }
        return Settings.from_environment(env)

    def test_default_is_off_and_exposed_in_summary(self):
        settings = self._settings()
        self.assertEqual(settings.codex_boxed_network, "off")
        self.assertEqual(settings.sanitized_summary()["codex_boxed_network"], "off")
        policy = AgentBoxPolicy.from_settings(settings)
        self.assertFalse(policy.codex_boxed_network)

    def test_accepts_on_and_off_case_insensitively(self):
        settings_on = self._settings(VIRTUOSO_CODEX_BOXED_NETWORK=" ON ")
        self.assertEqual(settings_on.codex_boxed_network, "on")
        self.assertTrue(AgentBoxPolicy.from_settings(settings_on).codex_boxed_network)

        settings_off = self._settings(VIRTUOSO_CODEX_BOXED_NETWORK="OFF")
        self.assertEqual(settings_off.codex_boxed_network, "off")
        self.assertFalse(AgentBoxPolicy.from_settings(settings_off).codex_boxed_network)

    def test_rejects_invalid_setting_value(self):
        for bad in ("true", "false", "required", "1", "yes"):
            with self.subTest(value=bad):
                with self.assertRaisesRegex(
                    ConfigurationError, "VIRTUOSO_CODEX_BOXED_NETWORK must be off or on"
                ):
                    self._settings(VIRTUOSO_CODEX_BOXED_NETWORK=bad)

    def test_policy_rejects_non_bool_codex_boxed_network(self):
        with self.assertRaisesRegex(ValueError, "codex_boxed_network must be a boolean"):
            AgentBoxPolicy(AGENT_BOX_OFF, codex_boxed_network="on")  # type: ignore[arg-type]


class CodexBoxedNetworkBehaviorTests(unittest.TestCase):
    def _baseline_argv(self, sandbox: str, project_path: Path, prompt: str = "work"):
        return [
            "codex",
            "--sandbox",
            sandbox,
            "--ask-for-approval",
            "never",
            "--cd",
            str(project_path),
            "exec",
            "--ephemeral",
            "--ignore-user-config",
            "--color",
            "never",
            prompt,
        ]

    def test_build_command_truth_table_only_enables_flag_when_all_three_conditions_hold(self):
        project = Path("/project")
        for boxed in (False, True):
            for mutation_required in (False, True):
                for setting_on in (False, True):
                    with self.subTest(
                        boxed=boxed,
                        mutation_required=mutation_required,
                        codex_boxed_network=setting_on,
                    ):
                        policy = AgentBoxPolicy(
                            AGENT_BOX_REQUIRED if boxed else AGENT_BOX_OFF,
                            codex_boxed_network=setting_on,
                        )
                        adapter = CodexAdapter(
                            "codex", "Codex", "codex", 5, box_policy=policy
                        )
                        access = WorkspaceAccessPolicy.for_workspace(
                            project, mutation_required=mutation_required
                        )
                        argv = adapter.build_command(
                            "codex", "work", project, access, boxed=boxed
                        )

                        # danger-full-access must never appear on any path.
                        self.assertNotIn("danger-full-access", argv)
                        self.assertNotIn(
                            "--dangerously-bypass-approvals-and-sandbox", argv
                        )

                        if boxed and mutation_required and setting_on:
                            self.assertEqual(
                                argv,
                                [
                                    "codex",
                                    "--sandbox",
                                    "workspace-write",
                                    "-c",
                                    "sandbox_workspace_write.network_access=true",
                                    "--ask-for-approval",
                                    "never",
                                    "--cd",
                                    str(project),
                                    "exec",
                                    "--ephemeral",
                                    "--ignore-user-config",
                                    "--color",
                                    "never",
                                    "work",
                                ],
                            )
                        else:
                            expected_sandbox = (
                                "workspace-write" if mutation_required else "read-only"
                            )
                            self.assertEqual(
                                argv, self._baseline_argv(expected_sandbox, project)
                            )
                            self.assertNotIn("-c", argv)
                            self.assertNotIn(
                                "sandbox_workspace_write.network_access=true", argv
                            )

    def _run_execute(
        self,
        *,
        box_mode: str,
        mutation_required: bool,
        codex_boxed_network: bool,
        box_available: bool = True,
    ):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        project = root / "demo"
        project.mkdir()
        task = project / "task.md"
        task.write_text("# Task\n", encoding="utf-8")
        stub_bin = _install_stub_executable(self, "codex")
        bwrap_bin = _install_stub_executable(self, "bwrap")
        path_value = f"{stub_bin}:{bwrap_bin}:{os.environ.get('PATH', '')}"

        env_policy = AgentEnvironmentPolicy(
            mode="allowlist",
            path=path_value,
            home=str(root / "agent-home"),
        )
        (root / "agent-home").mkdir()
        box_policy = AgentBoxPolicy(
            box_mode,
            projects_root=root,
            codex_boxed_network=codex_boxed_network,
            probe=lambda _network: BoxAvailability(
                box_available, "" if box_available else "bwrap unavailable"
            ),
        )
        runner = _RecordingCodexRunner()
        adapter = CodexAdapter(
            "codex",
            "Codex",
            "codex",
            5,
            process_runner=runner,
            environment_policy=env_policy,
            box_policy=box_policy,
        )
        access = WorkspaceAccessPolicy.for_workspace(
            project, mutation_required=mutation_required
        )
        with mock.patch("virtuoso.agent_box.shutil.which", return_value=f"{bwrap_bin}/bwrap"):
            result = adapter.execute(task, project, workspace_access=access)
        return result, runner, project

    def test_execute_boxed_write_with_setting_off_keeps_exact_baseline_argv(self):
        result, runner, project = self._run_execute(
            box_mode=AGENT_BOX_REQUIRED,
            mutation_required=True,
            codex_boxed_network=False,
        )
        self.assertTrue(result.success, result.stderr)
        self.assertEqual(len(runner.exec_calls), 1)
        argv, kwargs = runner.exec_calls[0]
        self.assertIn("launcher", kwargs)
        self.assertNotIn("-c", argv)
        self.assertNotIn("sandbox_workspace_write.network_access=true", argv)
        self.assertNotIn("danger-full-access", argv)
        self.assertEqual(
            argv[1:-1],
            self._baseline_argv("workspace-write", project)[1:-1],
        )
        self.assertIsNotNone(result.workspace_access)
        self.assertEqual(
            result.workspace_access.adapter_contract, "codex:sandbox+approval-never"
        )

    def test_execute_boxed_write_with_setting_on_adds_network_override(self):
        result, runner, _project = self._run_execute(
            box_mode=AGENT_BOX_REQUIRED,
            mutation_required=True,
            codex_boxed_network=True,
        )
        self.assertTrue(result.success, result.stderr)
        self.assertEqual(len(runner.exec_calls), 1)
        argv, kwargs = runner.exec_calls[0]
        self.assertIn("launcher", kwargs)
        self.assertEqual(argv[1:5], [
            "--sandbox",
            "workspace-write",
            "-c",
            "sandbox_workspace_write.network_access=true",
        ])
        self.assertNotIn("danger-full-access", argv)
        self.assertIsNotNone(result.workspace_access)
        self.assertEqual(
            result.workspace_access.adapter_contract, "codex:boxed+workspace-write-net"
        )

    def test_execute_boxed_read_only_with_setting_on_does_not_add_network_override(self):
        result, runner, project = self._run_execute(
            box_mode=AGENT_BOX_REQUIRED,
            mutation_required=False,
            codex_boxed_network=True,
        )
        self.assertTrue(result.success, result.stderr)
        self.assertEqual(len(runner.exec_calls), 1)
        argv, kwargs = runner.exec_calls[0]
        self.assertIn("launcher", kwargs)
        self.assertEqual(argv[1:-1], self._baseline_argv("read-only", project)[1:-1])
        self.assertNotIn("-c", argv)
        self.assertNotIn("danger-full-access", argv)
        self.assertEqual(
            result.workspace_access.adapter_contract, "codex:sandbox+approval-never"
        )

    def test_execute_unboxed_write_with_setting_on_does_not_add_network_override(self):
        result, runner, project = self._run_execute(
            box_mode=AGENT_BOX_OFF,
            mutation_required=True,
            codex_boxed_network=True,
        )
        self.assertTrue(result.success, result.stderr)
        self.assertEqual(len(runner.exec_calls), 1)
        argv, kwargs = runner.exec_calls[0]
        self.assertNotIn("launcher", kwargs)
        self.assertEqual(
            argv[1:-1], self._baseline_argv("workspace-write", project)[1:-1]
        )
        self.assertNotIn("-c", argv)
        self.assertNotIn("danger-full-access", argv)
        self.assertEqual(
            result.workspace_access.adapter_contract, "codex:sandbox+approval-never"
        )

    def test_execute_boxed_unavailable_fails_closed_without_starting_process(self):
        result, runner, _project = self._run_execute(
            box_mode=AGENT_BOX_REQUIRED,
            mutation_required=True,
            codex_boxed_network=True,
            box_available=False,
        )
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "agent_box_unavailable")
        self.assertEqual(runner.exec_calls, [])


class CodexBoxedNetworkDetectTests(unittest.TestCase):
    """detect() probes only CLI argv parsing (--version); it does not prove
    runtime network access is opened."""

    def _detect_with(
        self,
        *,
        box_mode: str,
        codex_boxed_network: bool,
        reject_boxed_network_probe: bool = False,
    ):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        stub_bin = _install_stub_executable(self, "codex")
        home_dir = Path(tmp.name) / "home"
        home_dir.mkdir()
        env_policy = AgentEnvironmentPolicy(
            mode="allowlist",
            path=stub_bin,
            home=str(home_dir),
        )
        box_policy = AgentBoxPolicy(
            box_mode,
            codex_boxed_network=codex_boxed_network,
        )
        runner = _RecordingCodexRunner(
            reject_boxed_network_probe=reject_boxed_network_probe
        )
        adapter = CodexAdapter(
            "codex",
            "Codex",
            "codex",
            5,
            process_runner=runner,
            environment_policy=env_policy,
            box_policy=box_policy,
        )
        capability = adapter.detect()
        parser_calls = [
            argv for argv, _kwargs in runner.calls if argv[-1] == "--version" and len(argv) > 2
        ]
        return capability, parser_calls

    def test_detect_skips_boxed_network_parser_probe_when_box_or_setting_off(self):
        for box_mode, setting_on in (
            (AGENT_BOX_OFF, False),
            (AGENT_BOX_OFF, True),
            (AGENT_BOX_REQUIRED, False),
        ):
            with self.subTest(box_mode=box_mode, codex_boxed_network=setting_on):
                capability, parser_calls = self._detect_with(
                    box_mode=box_mode, codex_boxed_network=setting_on
                )
                self.assertTrue(capability.supported, capability.reason)
                self.assertEqual(len(parser_calls), 2)
                for argv in parser_calls:
                    self.assertNotIn("-c", argv)
                    self.assertNotIn("danger-full-access", argv)

    def test_detect_runs_argv_parser_probe_when_box_and_setting_on(self):
        capability, parser_calls = self._detect_with(
            box_mode=AGENT_BOX_REQUIRED, codex_boxed_network=True
        )
        self.assertTrue(capability.supported, capability.reason)
        self.assertEqual(len(parser_calls), 3)
        boxed_probe = parser_calls[-1]
        self.assertEqual(
            boxed_probe[1:5],
            [
                "--sandbox",
                "workspace-write",
                "-c",
                "sandbox_workspace_write.network_access=true",
            ],
        )
        self.assertEqual(boxed_probe[-1], "--version")
        self.assertNotIn("danger-full-access", boxed_probe)

    def test_detect_fails_closed_when_boxed_network_argv_parser_probe_fails(self):
        capability, parser_calls = self._detect_with(
            box_mode=AGENT_BOX_REQUIRED,
            codex_boxed_network=True,
            reject_boxed_network_probe=True,
        )
        self.assertFalse(capability.supported)
        self.assertIn("argv parser probe", capability.reason or "")
        self.assertEqual(len(parser_calls), 3)


if __name__ == "__main__":
    unittest.main()
