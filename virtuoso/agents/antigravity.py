"""Antigravity CLI adapter."""

import re
import shutil
from pathlib import Path
from typing import List

from virtuoso.core.models import WorkspaceAccessPolicy

from .base import AgentCapability, BaseAgentAdapter


class AntigravityAdapter(BaseAgentAdapter):
    bounded_workspace_write_supported = True
    workspace_access_contract = "antigravity:exact-cwd+sandbox+mode"

    _supported_version = re.compile(r"^1\.1\.12$")
    _help_contract = (
        "--mode",
        "accept-edits",
        "plan",
        "--print",
        "--sandbox",
    )

    def detect(self) -> AgentCapability:
        """Verify the bounded, headless workspace contract before execution."""
        return self._detect_modes(("plan", "accept-edits"), self._help_contract)

    def detect_read_only(self) -> AgentCapability:
        """Verify only the pinned plan-mode contract for advisory execution."""
        return self._detect_modes(
            ("plan",), ("--mode", "plan", "--print", "--sandbox"),
        )

    def _detect_modes(self, modes, help_contract) -> AgentCapability:
        executable = shutil.which(self.executable_name)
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
        if not version_result.success or not self._supported_version.fullmatch(version):
            return self._unsupported(
                executable,
                version or None,
                "Antigravity version output is unsupported or ambiguous",
            )

        help_result = self._probe(executable, "--help")
        help_output = f"{help_result.stdout}\n{help_result.stderr}"
        if (
            not help_result.success
            or not all(token in help_output for token in help_contract)
        ):
            return self._unsupported(
                executable,
                version,
                "Antigravity bounded workspace contract is unsupported",
            )

        for mode in modes:
            parser_probe = self._probe(
                executable,
                "--output-format",
                "text",
                "--print",
                "--sandbox",
                "--mode",
                mode,
                "--version",
            )
            if not parser_probe.success:
                return self._unsupported(
                    executable,
                    version,
                    f"Antigravity {mode} argv contract probe failed",
                )

        return AgentCapability(
            True,
            executable,
            version,
            True,
            workspace_write_supported=self.bounded_workspace_write_supported,
        )

    def _probe(self, executable: str, *arguments: str):
        return self.process_runner.run(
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

    def build_command(
        self,
        executable: str,
        prompt: str,
        project_path: Path,
        workspace_access: WorkspaceAccessPolicy,
    ) -> List[str]:
        workspace = Path(project_path).resolve()
        if workspace_access.read_root != str(workspace):
            raise ValueError(
                "Antigravity workspace binding must match the exact execution root"
            )
        # BaseAgentAdapter passes this same normalized path as process cwd. Agy
        # 1.1.12 treats cwd as its primary workspace; --add-dir would duplicate it.
        mode = "accept-edits" if workspace_access.mutation_required else "plan"
        return [
            executable,
            "--output-format",
            "text",
            "--print",
            "--sandbox",
            "--mode",
            mode,
            prompt,
        ]
