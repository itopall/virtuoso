"""Vendor-neutral agent adapter contract."""

import shutil
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence

from virtuoso.core.models import ExecutionResult
from virtuoso.core.artifacts import ExecutionContextDelivery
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
        execution_path: Optional[Path] = None,
        execution_context: Optional[ExecutionContextDelivery] = None,
    ) -> ExecutionResult:
        project = Path(project_path).resolve()
        execution = Path(execution_path).resolve() if execution_path else project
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
        if not execution.is_dir():
            return ExecutionResult(
                success=False,
                agent=self.key,
                exit_code=None,
                stderr=f"Execution workspace does not exist: {execution}",
                error_type="workspace_invalid",
            )
        if execution != project and execution_context is None:
            return ExecutionResult(
                success=False,
                agent=self.key,
                exit_code=None,
                stderr="Bounded execution context is required for an isolated workspace",
                error_type="execution_context_missing",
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
        prompt = self.build_prompt(
            relative_task,
            execution_root=execution,
            execution_context=execution_context,
        )
        argv = self.build_command(capability.executable, prompt, execution)
        result = self.process_runner.run(
            argv,
            actor=self.key,
            cwd=execution,
            timeout_seconds=self.timeout_seconds,
            control=control,
        )
        result.process_success = result.success
        combined = f"{result.stdout}\n{result.stderr}".lower()
        if "rate limit" in combined or "quota" in combined:
            result.success = False
            result.error_type = "quota"
        return result

    def build_prompt(
        self,
        relative_task: Path,
        *,
        execution_root: Optional[Path] = None,
        execution_context: Optional[ExecutionContextDelivery] = None,
    ) -> str:
        task_reference = relative_task.as_posix()
        if execution_context is not None:
            workspace = Path(execution_root or ".").resolve()
            return (
                "All authoritative task context required for this attempt is "
                "provided inline below as a bounded immutable snapshot. Do not "
                "access files outside the workspace. Modify only project files "
                f"required by the task. Allowed workspace root: {workspace}. "
                "Canonical coordination metadata is not part of the workspace and "
                "must not be read or written. "
                f"Context ID: {execution_context.context_id}. Delivery fingerprint: "
                f"{execution_context.delivery_fingerprint}."
                " If specialist help would be useful, you may write only a strict "
                ".virtuoso-delegations.json proposal manifest in the workspace; "
                "it does not create a task or grant authority. Its version-1 shape is "
                "{\"schema_version\":1,\"delegations\":[{\"title\":str,"
                "\"description\":str,\"reason\":str,"
                "\"required_capabilities\":[str],\"preferred_capabilities\":[str],"
                "\"preferred_roles\":[str],\"expected_artifact_types\":[str]}]}."
                "\n\n--- BEGIN FROZEN EXECUTION CONTEXT ---\n"
                f"{execution_context.rendered}"
                "--- END FROZEN EXECUTION CONTEXT ---\n"
            )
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
