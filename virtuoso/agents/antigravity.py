"""Antigravity CLI adapter."""

import os
import re
import shutil
from pathlib import Path
from typing import List, Optional

from virtuoso.core.models import WorkspaceAccessPolicy

from .base import AgentCapability, BaseAgentAdapter
from .environment import AgentEnvironmentError


class AntigravityAdapter(BaseAgentAdapter):
    bounded_workspace_write_supported = True
    workspace_access_contract = "antigravity:exact-cwd+sandbox+mode"
    home_profile = "agy"
    credential_kind = "agy"

    # 1.5.24 fixes non-strict modes bypassing sensitive-path protections and
    # still passes the parser probes below without a model call (#207).
    _supported_version = re.compile(r"^1\.5\.24$")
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

    def detect_read_only(
        self, *, environment=None, inherit_environment: Optional[bool] = None,
    ) -> AgentCapability:
        """Verify only the pinned plan-mode contract for advisory execution."""
        return self._detect_modes(
            ("plan",),
            (
                "--mode", "plan", "--print", "--sandbox",
                "--output-format", "json", "--json-schema",
            ),
            environment=environment,
            inherit_environment=inherit_environment,
            structured_read_only=True,
            strict_output_encoding=True,
        )

    def _detect_modes(
        self, modes, help_contract, *, environment=None,
        inherit_environment: Optional[bool] = None,
        structured_read_only: bool = False,
        strict_output_encoding: bool = False,
    ) -> AgentCapability:
        if inherit_environment is None:
            # No explicit trusted caller environment: apply the adapter policy.
            if environment is not None:
                raise ValueError("An explicit environment requires inherit_environment")
            try:
                environment, inherit_environment = self.agent_environment(
                    include_credentials=False
                )
            except AgentEnvironmentError as error:
                return self._environment_unavailable(error)
        search_path = None
        if not inherit_environment:
            search_path = (environment or {}).get("PATH", os.defpath)
        executable = shutil.which(self.executable_name, path=search_path)
        if not executable:
            return AgentCapability(
                False,
                None,
                None,
                False,
                f"Executable not found: {self.executable_name}",
                self.bounded_workspace_write_supported,
            )
        version_result = self._probe(
            executable, "--version", environment=environment,
            inherit_environment=inherit_environment,
            strict_output_encoding=strict_output_encoding,
        )
        version = self._first_output_line(version_result)
        if not version_result.success or not self._supported_version.fullmatch(version):
            return self._unsupported(
                executable,
                version or None,
                "Antigravity version output is unsupported or ambiguous",
            )

        help_result = self._probe(
            executable, "--help", environment=environment,
            inherit_environment=inherit_environment,
            strict_output_encoding=strict_output_encoding,
        )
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
            arguments = [
                "--output-format", "text", "--print", "--sandbox",
                "--mode", mode, "--version",
            ]
            if structured_read_only:
                # The trailing version flag exits before provider execution while
                # still making the 1.1.12 parser consume the value after --print.
                arguments = [
                    "--output-format", "json",
                    "--json-schema", '{"type":"object"}',
                    "--sandbox", "--mode", mode,
                    "--print", "critic parser contract probe", "--version",
                ]
            parser_probe = self._probe(
                executable,
                *arguments,
                environment=environment,
                inherit_environment=inherit_environment,
                strict_output_encoding=strict_output_encoding,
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

    def _probe(
        self, executable: str, *arguments: str, environment=None,
        inherit_environment: bool = False,
        strict_output_encoding: bool = False,
    ):
        return self.process_runner.run(
            [executable, *arguments],
            actor=f"{self.key}:contract-probe",
            timeout_seconds=10,
            max_stdout_bytes=65536,
            max_stderr_bytes=65536,
            environment=environment,
            inherit_environment=inherit_environment,
            strict_output_encoding=strict_output_encoding,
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
