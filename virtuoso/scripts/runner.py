"""Safe argv-based execution for manifest-discovered scripts."""

import json
from pathlib import Path
from typing import Dict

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
        working_directories = {
            "plugin": manifest.plugin_dir,
            "project": Path(project_path).resolve(),
            "repository": Path(repository_path).resolve(),
        }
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
        environment["VIRTUOSO_PROJECT_PATH"] = str(Path(project_path).resolve())

        return self.process_runner.run(
            entrypoint,
            actor=f"script:{manifest.name}",
            cwd=cwd,
            timeout_seconds=manifest.timeout_seconds,
            environment=environment,
        )
