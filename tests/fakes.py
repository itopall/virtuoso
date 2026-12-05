from pathlib import Path
import subprocess
import sys
from typing import List, Optional

from virtuoso.agents.base import AgentCapability, BaseAgentAdapter
from virtuoso.core.models import ExecutionResult

# Where an operator installs a real agy (user install, legacy system install,
# pilot runtime). CI has none of them.
AGY_INSTALL_PATHS = (
    Path.home() / ".local" / "bin" / "agy",
    Path("/usr/local/bin/agy"),
    Path("/opt/virtuoso-agent-runtime/bin/agy"),
)


def installed_agy(version: str) -> Optional[Path]:
    """The first installed agy that reports ``version`` (``--version`` only:
    no login, no model call), or None so the caller skips."""
    for path in AGY_INSTALL_PATHS:
        if not path.is_file():
            continue
        try:
            result = subprocess.run(
                [str(path), "--version"], capture_output=True, text=True, timeout=10,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if (result.stdout or result.stderr).strip().splitlines()[:1] == [version]:
            return path
    return None


class FakeAdapter(BaseAgentAdapter):
    bounded_workspace_write_supported = True

    def __init__(self, key: str, results):
        super().__init__(key, key, "fake", 1)
        self.results = list(results)

    def detect(self):
        return AgentCapability(True, "fake", "fake-1", True)

    def build_command(
        self, executable: str, prompt: str, project_path: Path, workspace_access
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
    bounded_workspace_write_supported = True

    def __init__(self, key: str, script: str, timeout_seconds: float = 10):
        super().__init__(key, key, sys.executable, timeout_seconds)
        self.script = script

    def detect(self):
        return AgentCapability(True, sys.executable, "python", True)

    def build_command(
        self, executable: str, prompt: str, project_path: Path, workspace_access
    ) -> List[str]:
        return [executable, "-c", self.script]
