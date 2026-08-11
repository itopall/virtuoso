from pathlib import Path
from typing import List

from virtuoso.agents.base import AgentCapability, BaseAgentAdapter
from virtuoso.core.models import ExecutionResult


class FakeAdapter(BaseAgentAdapter):
    def __init__(self, key: str, results):
        super().__init__(key, key, "fake", 1)
        self.results = list(results)

    def detect(self):
        return AgentCapability(True, "fake", "fake-1", True)

    def build_command(
        self, executable: str, prompt: str, project_path: Path
    ) -> List[str]:
        return [executable, prompt]

    def execute(
        self, task_path: Path, project_path: Path, *, control=None
    ) -> ExecutionResult:
        result = self.results.pop(0)
        result.agent = self.key
        return result
