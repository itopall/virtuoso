"""Vendor-neutral agent adapter contract."""

import shutil
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence

from virtuoso.core.models import ExecutionResult
from virtuoso.process import ProcessControl, ProcessRunner


@dataclass(frozen=True)
class AgentCapability:
    available: bool
    executable: Optional[str]
    version: Optional[str]
    supported: bool
    reason: Optional[str] = None


class BaseAgentAdapter(ABC):
    version_arguments: Sequence[str] = ("--version",)

    def __init__(
        self,
        key: str,
        display_name: str,
        executable: str,
        timeout_seconds: float,
        process_runner: Optional[ProcessRunner] = None,
    ) -> None:
        self.key = key
        self.display_name = display_name
        self.executable_name = executable
        self.timeout_seconds = timeout_seconds
        self.process_runner = process_runner or ProcessRunner()

    def detect(self) -> AgentCapability:
        executable = shutil.which(self.executable_name)
        if not executable:
            return AgentCapability(
                available=False,
                executable=None,
                version=None,
                supported=False,
                reason=f"Executable not found: {self.executable_name}",
            )
        result = self.process_runner.run(
            [executable, *self.version_arguments],
            actor=self.key,
            timeout_seconds=10,
        )
        output = (result.stdout or result.stderr).strip()
        version = output.splitlines()[0] if output else None
        return AgentCapability(
            available=True,
            executable=executable,
            version=version,
            supported=result.success,
            reason=None if result.success else "Version probe returned non-zero",
        )

    def execute(
        self,
        task_path: Path,
        project_path: Path,
        *,
        control: Optional[ProcessControl] = None,
    ) -> ExecutionResult:
        project = Path(project_path).resolve()
        provided_task = Path(task_path)
        task = (
            provided_task.resolve()
            if provided_task.is_absolute()
            else (project / provided_task).resolve()
        )
        try:
            relative_task = task.relative_to(project)
        except ValueError:
            return ExecutionResult(
                success=False,
                agent=self.key,
                exit_code=None,
                stderr=f"Task path is outside project: {task}",
                error_type="invalid_task_path",
            )
        if not task.is_file():
            return ExecutionResult(
                success=False,
                agent=self.key,
                exit_code=None,
                stderr=f"Task file does not exist: {task}",
                error_type="invalid_task_path",
            )

        capability = self.detect()
        if (
            not capability.available
            or not capability.supported
            or not capability.executable
        ):
            return ExecutionResult(
                success=False,
                agent=self.key,
                exit_code=None,
                stderr=capability.reason or "Agent unavailable",
                error_type="unavailable" if not capability.available else "unsupported",
            )
        prompt = self.build_prompt(relative_task)
        argv = self.build_command(capability.executable, prompt, project)
        result = self.process_runner.run(
            argv,
            actor=self.key,
            cwd=project,
            timeout_seconds=self.timeout_seconds,
            control=control,
        )
        combined = f"{result.stdout}\n{result.stderr}".lower()
        if "rate limit" in combined or "quota" in combined:
            result.success = False
            result.error_type = "quota"
        return result

    def build_prompt(self, relative_task: Path) -> str:
        task_reference = relative_task.as_posix()
        return (
            "Work on the task described in "
            f"{task_reference}. Before changing code, read .ai/CONTEXT.md, "
            ".ai/conventions.md, and .ai/handoff.md when they exist. "
            "Apply the task in the current project and preserve existing user data."
        )

    @abstractmethod
    def build_command(
        self, executable: str, prompt: str, project_path: Path
    ) -> List[str]:
        raise NotImplementedError
