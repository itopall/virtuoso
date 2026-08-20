"""Antigravity CLI adapter."""

from pathlib import Path
from typing import List

from virtuoso.core.models import WorkspaceAccessPolicy

from .base import BaseAgentAdapter


class AntigravityAdapter(BaseAgentAdapter):
    bounded_workspace_write_supported = True
    workspace_access_contract = "antigravity:sandbox+mode"

    def build_command(
        self,
        executable: str,
        prompt: str,
        project_path: Path,
        workspace_access: WorkspaceAccessPolicy,
    ) -> List[str]:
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
