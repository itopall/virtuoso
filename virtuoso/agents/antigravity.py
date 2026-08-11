"""Antigravity CLI adapter."""

from pathlib import Path
from typing import List

from .base import BaseAgentAdapter


class AntigravityAdapter(BaseAgentAdapter):
    def build_command(
        self, executable: str, prompt: str, project_path: Path
    ) -> List[str]:
        return [executable, "--output-format", "text", "--print", prompt]
