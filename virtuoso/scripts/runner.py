"""Safe argv-based execution for manifest-discovered scripts."""

import json
from pathlib import Path
from typing import Dict

from virtuoso.boxed_runner import BoxedProcessRunner
from virtuoso.core.models import Event, ExecutionResult
from virtuoso.process import ProcessRunner

from .registry import ScriptManifest


class ScriptRunner:
    def __init__(self, process_runner: ProcessRunner = None) -> None:
        self.process_runner = process_runner or ProcessRunner()

    def run(
        self,
        manifest: ScriptManifest,
        event: Event,
        *,
        project_path: Path,
        repository_path: Path,
    ) -> ExecutionResult:
        canonical_project = Path(project_path).resolve()
        working_directories = {
            "plugin": manifest.plugin_dir,
            # Backward-compatible: project continues to mean canonical project.
            "project": canonical_project,
            "canonical_project": canonical_project,
            "repository": Path(repository_path).resolve(),
        }
        if manifest.working_directory == "task_workspace":
            raw_workspace = event.payload.get("workspace_path")
            if not isinstance(raw_workspace, str) or not raw_workspace:
                return ExecutionResult(
                    False,
                    f"script:{manifest.name}",
                    None,
                    stderr="Event does not contain a task workspace path",
                    error_type="workspace_invalid",
                )
            candidate = (canonical_project.parent / raw_workspace).resolve()
            try:
                candidate.relative_to(canonical_project.parent.resolve())
            except ValueError:
                return ExecutionResult(
                    False,
                    f"script:{manifest.name}",
                    None,
                    stderr="Task workspace path escapes projects root",
                    error_type="workspace_invalid",
                )
            if not candidate.is_dir():
                return ExecutionResult(
                    False,
                    f"script:{manifest.name}",
                    None,
                    stderr="Task workspace path is unavailable",
                    error_type="workspace_invalid",
                )
            working_directories["task_workspace"] = candidate
        cwd = working_directories[manifest.working_directory]
        entrypoint = list(manifest.entrypoint)
        executable = Path(entrypoint[0])
        if not executable.is_absolute() and (manifest.plugin_dir / executable).exists():
            entrypoint[0] = str((manifest.plugin_dir / executable).resolve())
        for index, argument in enumerate(entrypoint[1:], start=1):
            candidate = Path(argument)
            if (
                not argument.startswith("-")
                and not candidate.is_absolute()
                and (manifest.plugin_dir / candidate).is_file()
            ):
                entrypoint[index] = str((manifest.plugin_dir / candidate).resolve())

        environment: Dict[str, str] = {}
        environment["VIRTUOSO_EVENT_JSON"] = json.dumps(
            event.to_dict(), ensure_ascii=False
        )
        environment["VIRTUOSO_PROJECT_PATH"] = str(canonical_project)
        environment["VIRTUOSO_WORKSPACE_PATH"] = str(
            working_directories.get("task_workspace", "")
        )

        if isinstance(self.process_runner, BoxedProcessRunner):
            return self.process_runner.run(
                entrypoint,
                actor=f"script:{manifest.name}",
                cwd=cwd,
                timeout_seconds=manifest.timeout_seconds,
                environment=environment,
                extra_read_only=(manifest.plugin_dir,),
            )
        return self.process_runner.run(
            entrypoint,
            actor=f"script:{manifest.name}",
            cwd=cwd,
            timeout_seconds=manifest.timeout_seconds,
            environment=environment,
        )
