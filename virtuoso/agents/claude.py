"""Claude Code CLI adapter."""

from pathlib import Path
from typing import List

from .base import BaseAgentAdapter


class ClaudeAdapter(BaseAgentAdapter):
    def build_command(
        self, executable: str, prompt: str, project_path: Path
    ) -> List[str]:
        return [executable, "--print", "--output-format", "text", prompt]


ClaudeCodeAdapter = ClaudeAdapter
