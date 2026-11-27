"""Codex CLI adapter."""

import re
from pathlib import Path
from typing import List, Optional

from virtuoso.core.models import WorkspaceAccessPolicy

from .base import AgentCapability, BaseAgentAdapter
from .environment import AgentEnvironmentError


class CodexAdapter(BaseAgentAdapter):
    bounded_workspace_write_supported = True
    workspace_access_contract = "codex:sandbox+approval-never"
    boxed_network_access_contract = "codex:boxed+workspace-write-net"
    _boxed_network_config_override = "sandbox_workspace_write.network_access=true"
    credential_kind = "codex"
    home_profile = "codex"

    _version_pattern = re.compile(r"^codex-cli (\d+)\.(\d+)\.(\d+)$")
    _root_help_contract = (
        "--sandbox",
        "read-only",
        "workspace-write",
        "--ask-for-approval",
        "never",
    )
    _exec_help_contract = (
        "Run Codex non-interactively",
        "--cd",
        "--ephemeral",
        "--ignore-user-config",
        "--color",
    )

    def detect(self) -> AgentCapability:
        """Verify the exact non-interactive sandbox contract before execution."""
        try:
            environment, _ = self.agent_environment(include_credentials=False)
        except AgentEnvironmentError as error:
            return self._environment_unavailable(error)
        executable = self._which(environment)
        if not executable:
            return AgentCapability(
                False,
                None,
                None,
                False,
                f"Executable not found: {self.executable_name}",
                self.bounded_workspace_write_supported,
            )
        version_result = self._probe(executable, "--version")
        version = self._first_output_line(version_result)
        if not version_result.success or not self._version_pattern.fullmatch(version):
            return self._unsupported(
                executable,
                version or None,
                "Codex version output is unsupported or ambiguous",
            )

        root_help = self._probe(executable, "--help")
        exec_help = self._probe(executable, "exec", "--help")
        if (
            not root_help.success
            or not exec_help.success
            or not all(token in root_help.stdout for token in self._root_help_contract)
            or not all(token in exec_help.stdout for token in self._exec_help_contract)
        ):
            return self._unsupported(
                executable, version, "Codex non-interactive sandbox contract is unsupported"
            )

        for sandbox in ("read-only", "workspace-write"):
            parser_probe = self._probe(
                executable,
                "--sandbox",
                sandbox,
                "--ask-for-approval",
                "never",
                "--cd",
                ".",
                "exec",
                "--ephemeral",
                "--ignore-user-config",
                "--color",
                "never",
                "--version",
            )
            if not parser_probe.success:
                return self._unsupported(
                    executable,
                    version,
                    f"Codex {sandbox} argv contract probe failed",
                )
        if self.box_policy.required and self.box_policy.codex_boxed_network:
            # Argv parser probe only: --version exits before execution, so a
            # passing probe verifies CLI flag parsing and does not prove that
            # network access is opened at runtime.
            boxed_net_probe = self._probe(
                executable,
                "--sandbox",
                "workspace-write",
                "-c",
                self._boxed_network_config_override,
                "--ask-for-approval",
                "never",
                "--cd",
                ".",
                "exec",
                "--ephemeral",
                "--ignore-user-config",
                "--color",
                "never",
                "--version",
            )
            if not boxed_net_probe.success:
                return self._unsupported(
                    executable,
                    version,
                    "Codex boxed network argv parser probe failed",
                )
        return AgentCapability(
            True,
            executable,
            version,
            True,
            workspace_write_supported=self.bounded_workspace_write_supported,
        )

    def _probe(self, executable: str, *arguments: str):
        return self._run_agent_process(
            [executable, *arguments],
            actor=f"{self.key}:contract-probe",
            timeout_seconds=10,
            max_stdout_bytes=65536,
            max_stderr_bytes=65536,
        )

    @staticmethod
    def _first_output_line(result) -> str:
        output = (result.stdout or result.stderr).strip()
        return output.splitlines()[0] if output else ""

    def _unsupported(
        self, executable: str, version: str | None, reason: str
    ) -> AgentCapability:
        return AgentCapability(
            True,
            executable,
            version,
            False,
            reason,
            self.bounded_workspace_write_supported,
        )

    def _boxed_network_enabled(
        self, workspace_access: WorkspaceAccessPolicy, *, boxed: bool
    ) -> bool:
        return bool(
            boxed
            and workspace_access.mutation_required
            and self.box_policy.codex_boxed_network
        )

    def _workspace_access_contract(
        self, policy: WorkspaceAccessPolicy, *, boxed: bool = False
    ) -> str:
        if self._boxed_network_enabled(policy, boxed=boxed):
            return self.boxed_network_access_contract
        return self.workspace_access_contract

    def _codex_boxed_network_evidence(
        self, policy: WorkspaceAccessPolicy, *, boxed: bool = False
    ) -> Optional[bool]:
        return self._boxed_network_enabled(policy, boxed=boxed)

    def _build_execution_command(
        self,
        executable: str,
        prompt: str,
        project_path: Path,
        workspace_access: WorkspaceAccessPolicy,
        *,
        boxed: bool = False,
        skills_enabled: bool = False,
    ) -> List[str]:
        # Codex reads delivered skills from its home; no switch is needed.
        del skills_enabled
        return self.build_command(
            executable, prompt, project_path, workspace_access, boxed=boxed
        )

    def build_command(
        self,
        executable: str,
        prompt: str,
        project_path: Path,
        workspace_access: WorkspaceAccessPolicy,
        *,
        boxed: bool = False,
    ) -> List[str]:
        sandbox = (
            "workspace-write" if workspace_access.mutation_required else "read-only"
        )
        argv = [
            executable,
            "--sandbox",
            sandbox,
        ]
        if self._boxed_network_enabled(workspace_access, boxed=boxed):
            argv.extend(["-c", self._boxed_network_config_override])
        argv.extend(
            [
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
        )
        return argv
