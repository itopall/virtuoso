"""Codex CLI adapter."""

from pathlib import Path
from typing import List

from virtuoso.core.models import WorkspaceAccessPolicy

from .base import BaseAgentAdapter


class CodexAdapter(BaseAgentAdapter):
    bounded_workspace_write_supported = True
    workspace_access_contract = "codex:workspace-write-sandbox"

    def build_command(
        self,
        executable: str,
        prompt: str,
        project_path: Path,
        workspace_access: WorkspaceAccessPolicy,
    ) -> List[str]:
        sandbox = (
            "workspace-write" if workspace_access.mutation_required else "read-only"
        )
        argv = [
            executable,
            "exec",
            "--cd",
            str(project_path),
            "--sandbox",
            sandbox,
        ]
        if workspace_access.mutation_required:
            argv.append("--approve-for-me")
        argv.extend(
            [
                "--ephemeral",
                "--ignore-user-config",
                "--color",
                "never",
                prompt,
            ]
        )
        return argv
