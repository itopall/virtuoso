"""Claude Code CLI adapter."""

from pathlib import Path
from typing import List

from virtuoso.core.models import WorkspaceAccessPolicy
from virtuoso.skill_bundle import observe_claude_stream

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
        del boxed
        return self.build_command(
            executable, prompt, project_path, workspace_access, skills_enabled=skills_enabled
        )

    def build_command(
        self,
        executable: str,
        prompt: str,
        project_path: Path,
        workspace_access: WorkspaceAccessPolicy,
        *,
        skills_enabled: bool = False,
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
        if skills_enabled:
            tools += ",Skill"
            output_format = "stream-json"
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
            tools,
            "--",
            prompt,
        ]


    def _observe_skill_use(self, result, delivered, *, skill_tool: bool):
        if not skill_tool:
            return super()._observe_skill_use(result, delivered, skill_tool=skill_tool)
        text, observation = observe_claude_stream(result.stdout or "", delivered)
        result.stdout = text
        return observation


ClaudeCodeAdapter = ClaudeAdapter
