"""Shared subprocess execution boundary for agents and scripts."""

import os
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Callable, Mapping, Optional, Sequence

from .core.models import ExecutionResult


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class ProcessControl:
    on_started: Optional[Callable[[int], None]] = None
    on_heartbeat: Optional[Callable[[], None]] = None
    is_cancel_requested: Optional[Callable[[], bool]] = None
    heartbeat_seconds: float = 30.0
    cancel_grace_seconds: float = 5.0


class ProcessRunner:
    def run(
        self,
        argv: Sequence[str],
        *,
        actor: str,
        cwd: Optional[Path] = None,
        timeout_seconds: Optional[float] = None,
        environment: Optional[Mapping[str, str]] = None,
        control: Optional[ProcessControl] = None,
    ) -> ExecutionResult:
        started_at = _utc_now()
        started = monotonic()
        env = dict(os.environ)
        if environment:
            env.update(environment)
        try:
            process = subprocess.Popen(
                list(argv),
                cwd=Path(cwd).resolve() if cwd else None,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            if control and control.on_started:
                try:
                    control.on_started(process.pid)
                except Exception as error:
                    stdout, stderr = _terminate(process, control.cancel_grace_seconds)
                    return ExecutionResult(
                        success=False,
                        agent=actor,
                        exit_code=process.returncode,
                        stdout=stdout,
                        stderr=f"Execution tracking failed: {error}",
                        error_type="tracking_error",
                        started_at=started_at,
                        finished_at=_utc_now(),
                        duration_seconds=monotonic() - started,
                    )

            last_heartbeat = monotonic()
            while True:
                elapsed = monotonic() - started
                if timeout_seconds is not None and elapsed >= timeout_seconds:
                    stdout, stderr = _terminate(
                        process,
                        control.cancel_grace_seconds if control else 1.0,
                    )
                    return ExecutionResult(
                        success=False,
                        agent=actor,
                        exit_code=process.returncode,
                        stdout=stdout,
                        stderr=stderr,
                        error_type="timeout",
                        started_at=started_at,
                        finished_at=_utc_now(),
                        duration_seconds=monotonic() - started,
                    )

                if control:
                    try:
                        if (
                            control.is_cancel_requested
                            and control.is_cancel_requested()
                        ):
                            stdout, stderr = _terminate(
                                process, control.cancel_grace_seconds
                            )
                            return ExecutionResult(
                                success=False,
                                agent=actor,
                                exit_code=process.returncode,
                                stdout=stdout,
                                stderr=stderr,
                                error_type="cancelled",
                                started_at=started_at,
                                finished_at=_utc_now(),
                                duration_seconds=monotonic() - started,
                            )
                        if (
                            control.on_heartbeat
                            and monotonic() - last_heartbeat
                            >= max(0.1, control.heartbeat_seconds)
                        ):
                            control.on_heartbeat()
                            last_heartbeat = monotonic()
                    except Exception as error:
                        stdout, _ = _terminate(process, control.cancel_grace_seconds)
                        return ExecutionResult(
                            success=False,
                            agent=actor,
                            exit_code=process.returncode,
                            stdout=stdout,
                            stderr=f"Execution tracking failed: {error}",
                            error_type="tracking_error",
                            started_at=started_at,
                            finished_at=_utc_now(),
                            duration_seconds=monotonic() - started,
                        )
                try:
                    stdout, stderr = process.communicate(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    continue

            return ExecutionResult(
                success=process.returncode == 0,
                agent=actor,
                exit_code=process.returncode,
                stdout=stdout or "",
                stderr=stderr or "",
                error_type=None if process.returncode == 0 else "nonzero_exit",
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
def _terminate(process: subprocess.Popen, grace_seconds: float) -> tuple[str, str]:
    if process.poll() is None:
        process.terminate()
    try:
        stdout, stderr = process.communicate(timeout=max(0.0, grace_seconds))
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
    return stdout or "", stderr or ""
