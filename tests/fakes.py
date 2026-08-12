from pathlib import Path
import sys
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
        self,
        task_path: Path,
        project_path: Path,
        *,
        control=None,
        execution_path=None,
    ) -> ExecutionResult:
        result = self.results.pop(0)
        result.agent = self.key
        return result


class ScriptAdapter(BaseAgentAdapter):
    def __init__(self, key: str, script: str, timeout_seconds: float = 10):
        super().__init__(key, key, sys.executable, timeout_seconds)
        self.script = script

    def detect(self):
        return AgentCapability(True, sys.executable, "python", True)

    def build_command(
        self, executable: str, prompt: str, project_path: Path
    ) -> List[str]:
        return [executable, "-c", self.script]
