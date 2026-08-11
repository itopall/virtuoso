"""Shared subprocess execution boundary for agents and scripts."""

import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Mapping, Optional, Sequence

from .core.models import ExecutionResult


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ProcessRunner:
    def run(
        self,
        argv: Sequence[str],
        *,
        actor: str,
        cwd: Optional[Path] = None,
        timeout_seconds: Optional[float] = None,
        environment: Optional[Mapping[str, str]] = None,
    ) -> ExecutionResult:
        started_at = _utc_now()
        started = monotonic()
        env = dict(os.environ)
        if environment:
            env.update(environment)
        try:
            completed = subprocess.run(
                list(argv),
                cwd=Path(cwd).resolve() if cwd else None,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout_seconds,
                check=False,
            )
            return ExecutionResult(
                success=completed.returncode == 0,
                agent=actor,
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
                agent=actor,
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
                agent=actor,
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
