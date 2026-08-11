"""Safe argv-based execution for manifest-discovered scripts."""

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Dict

from virtuoso.core.models import Event, ExecutionResult

from .registry import ScriptManifest


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ScriptRunner:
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

        environment: Dict[str, str] = dict(os.environ)
        environment["VIRTUOSO_EVENT_JSON"] = json.dumps(
            event.to_dict(), ensure_ascii=False
        )
        environment["VIRTUOSO_PROJECT_PATH"] = str(Path(project_path).resolve())

        started_at = _utc_now()
        started = monotonic()
        try:
            completed = subprocess.run(
                entrypoint,
                cwd=cwd,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=manifest.timeout_seconds,
                check=False,
            )
            return ExecutionResult(
                success=completed.returncode == 0,
                agent=f"script:{manifest.name}",
                exit_code=completed.returncode,
                stdout=completed.stdout or "",
                stderr=completed.stderr or "",
                error_type=None if completed.returncode == 0 else "nonzero_exit",
                started_at=started_at,
                finished_at=_utc_now(),
                duration_seconds=monotonic() - started,
            )
        except subprocess.TimeoutExpired as error:
            return ExecutionResult(
                success=False,
                agent=f"script:{manifest.name}",
                exit_code=None,
                stdout=_as_text(error.stdout),
                stderr=_as_text(error.stderr),
                error_type="timeout",
                started_at=started_at,
                finished_at=_utc_now(),
                duration_seconds=monotonic() - started,
            )
        except OSError as error:
            return ExecutionResult(
                success=False,
                agent=f"script:{manifest.name}",
                exit_code=None,
                stderr=str(error),
                error_type="unavailable",
                started_at=started_at,
                finished_at=_utc_now(),
                duration_seconds=monotonic() - started,
            )


def _as_text(value) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
