"""Claude Code CLI adapter."""

from pathlib import Path
from typing import List

from virtuoso.core.models import WorkspaceAccessPolicy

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
        # run (ADR 0030); it reads them, nothing else is added.
        if skills_enabled:
            tools += ",Skill"
        return [
            executable,
            "--print",
            "--output-format",
            "text",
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


ClaudeCodeAdapter = ClaudeAdapter
