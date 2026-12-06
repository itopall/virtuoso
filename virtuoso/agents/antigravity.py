"""Antigravity CLI adapter."""

import dataclasses
import os
import re
import shutil
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from virtuoso.agent_home import RunHome, agy_settings, home_profile
from virtuoso.core.artifacts import ExecutionContextDelivery
from virtuoso.core.models import WorkspaceAccessPolicy

from .base import AgentCapability, BaseAgentAdapter
from .environment import AgentEnvironmentError

# ADR 0035: the command rules every agy run home gets. Read-only inspection
# and the validation checks are allowed; git's network and state-changing
# subcommands are denied. Verified live against agy 1.5.25 (#207): rules apply
# in headless --print, chained commands are denied, deny wins over allow, and
# rules match the command name (an absolute path does not bypass them).
INSPECTION_COMMANDS = (
    "ls", "cat", "head", "tail", "wc", "grep",
    "git status", "git diff", "git log", "git show",
)
DENIED_GIT_SUBCOMMANDS = (
    "push", "fetch", "pull", "clone", "remote", "config", "commit",
    "reset", "checkout", "switch", "rebase", "merge",
)
# Never a rule, with or without arguments: a shell, launcher or general
# interpreter runs anything (`bash -c …`, `env …`, `xargs …`), find -exec does
# too, and git's own rules are the fixed ones above (ADR 0035, Decision 2).
_NEVER_RULE = frozenset({
    "bash", "sh", "zsh", "dash", "fish", "env", "sudo", "xargs", "find",
    "node", "perl", "ruby", "git", "npx", "uvx", "pipx",
})
_PYTHON = re.compile(r"python[0-9.]*")


def validation_rule(command: Sequence[str]) -> List[str]:
    """``command(...)`` targets for one validation check's argv: the
    executable's name, then its flags and a ``-m`` module, stopping at the
    first other argument. Python is allowed only as ``python -m <module>``
    (never ``-c``) and gives both ``python3`` and ``python``. Empty for a
    shell, launcher or other never-rule command, a bare name, or a wildcard."""
    if not command:
        return []
    name = os.path.basename(str(command[0]))
    if not name or name in _NEVER_RULE:
        return []
    parts = [name]
    previous = ""
    for argument in command[1:]:
        argument = str(argument)
        if argument.startswith("-") or previous == "-m":
            parts.append(argument)
            previous = argument
            continue
        break
    if any("*" in part or not part for part in parts):
        return []
    if _PYTHON.fullmatch(name):
        flags = parts[1:]
        if "-c" in flags or "-m" not in flags or flags[-1] == "-m":
            return []
        return [" ".join(["python3", *flags]), " ".join(["python", *flags])]
    return [" ".join(parts)]


def command_permissions(validation_commands: Sequence[Sequence[str]] = ()) -> Dict[str, List[str]]:
    """The run-home ``permissions`` block of ADR 0035."""
    allowed: List[str] = list(INSPECTION_COMMANDS)
    for command in validation_commands:
        for target in validation_rule(command):
            if target not in allowed:
                allowed.append(target)
    return {
        "allow": [f"command({target})" for target in allowed],
        "deny": [f"command(git {name})" for name in DENIED_GIT_SUBCOMMANDS],
    }


def command_contract(validation_commands: Sequence[Sequence[str]] = ()) -> str:
    """The prompt section that tells agy the run home's command rules.

    agy does not know the ADR 0035 rules until one refuses a command, and in
    headless --print the first refusal ends the whole run (#207: after a
    correct edit agy asked for `rm -rf __pycache__ && python3 -m unittest …
    && git status --short`). The rules stay the enforcement; this only states
    them so a run does not end on a command it would never be granted."""
    allowed = [rule[len("command("):-1] for rule in command_permissions(validation_commands)["allow"]]
    listed = ", ".join(f"`{target}`" for target in allowed)
    return (
        "\n\nCommand rules for this run (enforced; any other command is refused "
        "and the refusal ends the run): you may run only these commands, each "
        f"followed by its own arguments: {listed}. Run exactly one command per "
        "call: no `&&`, `||`, `;`, pipes, redirection or subshells. Never "
        "delete, move or clean up files or directories (leave generated "
        "files such as `__pycache__` alone). Read, search and edit files with "
        "your file tools, not with commands. Never run git commands that "
        "change the repository or reach a network."
    )


class AntigravityAdapter(BaseAgentAdapter):
    bounded_workspace_write_supported = True
    workspace_access_contract = "antigravity:exact-cwd+sandbox+mode"
    home_profile = "agy"
    credential_kind = "agy"
    # agy updates itself in place by default; the version below is pinned and
    # a new one is taken deliberately, so no spawn may start the updater (#207).
    # Never a PYTHON*/LD_*/... name: the controlled runner refuses denied
    # variables, and the refusal broke every route (#207, 8ebea5e). Bytecode
    # left by an allowed test run is excluded from product changes anyway,
    # and the command contract tells agy to leave `__pycache__` alone.
    fixed_environment = {"AGY_CLI_DISABLE_AUTO_UPDATE": "1"}
    # Observed with 1.5.25 in the box (#207): when a tool needs a permission
    # headless mode cannot ask for, agy prints this on stderr, does nothing
    # and exits 0, e.g. `jetski: no output produced — a tool required the
    # "command" permission that headless mode cannot prompt for, so it was
    # auto-denied.`
    denied_tool_markers = ("jetski: no output produced",)

    # 1.5.24 fixed non-strict modes bypassing sensitive-path protections; 1.5.25
    # (reviewed changelog, #207) parses the argv below the same way and passes
    # the parser probes without a model call.
    _supported_version = re.compile(r"^1\.5\.25$")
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
            # The exact build_command argv with a probe prompt; the trailing
            # version flag exits before provider execution, after the parser
            # has taken the value after --print (#207: a flag order the CLI
            # rejects must fail here, not at execution).
            arguments = [
                "--output-format", "text", "--sandbox", "--mode", mode,
                "--print", "parser contract probe", "--version",
            ]
            if structured_read_only:
                # The trailing version flag exits before provider execution while
                # still making the parser consume the value after --print.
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

    def _mode(self, workspace_access: WorkspaceAccessPolicy) -> str:
        """ADR 0035, Decision 5: under the required agent box agy always runs
        accept-edits; a read-only task is read-only because the box binds its
        workspace read-only. agy's plan mode answers with a plan artifact that
        the run home discards. Without the required box nothing binds the
        workspace read-only, so a read-only task keeps plan mode."""
        if workspace_access.mutation_required or self.box_policy.required:
            return "accept-edits"
        return "plan"

    def build_prompt(
        self,
        relative_task: Path,
        *,
        execution_root: Optional[Path] = None,
        execution_context: Optional[ExecutionContextDelivery] = None,
        workspace_access: Optional[WorkspaceAccessPolicy] = None,
    ) -> str:
        """The base prompt plus the command rules agy runs under (#207)."""
        return super().build_prompt(
            relative_task,
            execution_root=execution_root,
            execution_context=execution_context,
            workspace_access=workspace_access,
        ) + command_contract(self.validation_commands)

    def _open_run_home(self, environment: Optional[dict], workspace: Path) -> Optional[RunHome]:
        """The agy run home with ADR 0035's command rules in its settings.json."""
        root = self.environment_policy.run_homes_root
        profile = home_profile(self.home_profile)
        if root is None or profile is None or environment is None:
            return None
        permissions = command_permissions(self.validation_commands)
        templates = dict(profile.templates)
        templates[".gemini/antigravity-cli/settings.json"] = (
            lambda existing, workspace_path: agy_settings(existing, workspace_path, permissions)
        )
        return RunHome.open(
            Path(root), dataclasses.replace(profile, templates=templates), environment, workspace,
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
        # treats cwd as its primary workspace; --add-dir would duplicate it.
        mode = self._mode(workspace_access)
        # agy 1.5.24's --print takes the prompt as its value: anything right
        # after it is the prompt, and a flag there is refused (#207).
        return [
            executable,
            "--output-format",
            "text",
            "--sandbox",
            "--mode",
            mode,
            "--print",
            prompt,
        ]
