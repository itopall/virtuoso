"""Codex CLI adapter."""

from pathlib import Path
from typing import List

from .base import BaseAgentAdapter


class CodexAdapter(BaseAgentAdapter):
    def build_command(
        self, executable: str, prompt: str, project_path: Path
    ) -> List[str]:
        return [
            executable,
            "exec",
            "--cd",
            str(project_path),
            "--color",
            "never",
            prompt,
        ]
