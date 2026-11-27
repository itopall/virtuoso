"""Claude Code CLI adapter."""

from pathlib import Path
import re
from typing import List, Optional, Sequence

from virtuoso.core.models import WorkspaceAccessPolicy
from virtuoso.skill_bundle import (
    CLAUDE_DENIED_SKILLS,
    REASON_CLI_VERSION_UNTESTED,
    claude_version_tested,
    observe_claude_stream,
)

_SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

from .base import BaseAgentAdapter


class ClaudeAdapter(BaseAgentAdapter):
    quota_error_markers = (
        *BaseAgentAdapter.quota_error_markers,
        "you've hit your session limit",
    )
    bounded_workspace_write_supported = True
    workspace_access_contract = "claude:sandbox+permission-mode"
    credential_kind = "claude"
    home_profile = "claude"
    skill_tool_supported = True
    # Claude Code auto-allows a plain prompt skill with no permission rule,
    # so --allowedTools does not keep other skills out (Phase 24D.4, L2).
    # Deny rules for the known built-in skills and the plugin switch are
    # prevention for known names only; a run that still calls another skill
    # is rejected (skill_policy_violation). Until a live run proves the
    # prevention holds, Claude skill runs stay refused (Phase 24D.5).
    skill_enforcement_verified = False

    def _build_execution_command(
        self,
        executable: str,
        prompt: str,
        project_path: Path,
        workspace_access: WorkspaceAccessPolicy,
        *,
        boxed: bool = False,
        skills_enabled: bool = False,
        skill_names: Sequence[str] = (),
    ) -> List[str]:
        del boxed
        return self.build_command(
            executable, prompt, project_path, workspace_access,
            skills_enabled=skills_enabled, skill_names=skill_names,
        )

    def build_command(
        self,
        executable: str,
        prompt: str,
        project_path: Path,
        workspace_access: WorkspaceAccessPolicy,
        *,
        skills_enabled: bool = False,
        skill_names: Sequence[str] = (),
    ) -> List[str]:
        mode = "acceptEdits" if workspace_access.mutation_required else "plan"
        tools = (
            "Read,Glob,Grep,Edit,Write,Bash"
            if workspace_access.mutation_required
            else "Read,Glob,Grep"
        )
        # The Skill tool only when a verified bundle delivered skills to this
        # run (ADR 0030); it reads them, nothing else is added. Such a run
        # streams JSON events so its Skill calls can be observed; the stream
        # is reduced to the final result text afterwards (observe_skill_use).
        output_format = "text"
        allowed = tools
        denied: List[str] = []
        if skills_enabled:
            tools += ",Skill"
            output_format = "stream-json"
            # Only the routed skills are pre-approved: Skill(<name>) per
            # delivered skill. Any other skill the CLI knows (its built-in
            # plugins') would need an approval no one can give in --print
            # mode, so its call is denied (Phase 24D.2, E1).
            names = [name for name in skill_names if _SKILL_NAME.match(name)]
            if names:
                allowed += "," + ",".join(f"Skill({name})" for name in names)
            # Deny rules are checked before Claude's auto-allow: every known
            # built-in skill that was not delivered is denied by name.
            denied = [name for name in CLAUDE_DENIED_SKILLS if name not in names]
        return [
            executable,
            "--print",
            "--output-format",
            output_format,
            *(("--verbose",) if output_format == "stream-json" else ()),
            "--no-session-persistence",
            "--permission-mode",
            mode,
            "--tools",
            tools,
            "--allowedTools",
            allowed,
            *(("--disallowedTools", ",".join(f"Skill({name})" for name in denied)) if denied else ()),
            "--",
            prompt,
        ]


    def _skill_version_refusal(self, version: Optional[str]) -> Optional[str]:
        # The deny list is per CLI version: an untested Claude gets no
        # skills (fail closed, Phase 24E).
        if claude_version_tested(version):
            return None
        return REASON_CLI_VERSION_UNTESTED

    def _observe_skill_use(self, result, delivered, *, skill_tool: bool):
        if not skill_tool:
            return super()._observe_skill_use(result, delivered, skill_tool=skill_tool)
        text, observation = observe_claude_stream(
            result.stdout or "", delivered, offered_allowed=CLAUDE_DENIED_SKILLS
        )
        result.stdout = text
        return observation


ClaudeCodeAdapter = ClaudeAdapter
