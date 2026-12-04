"""Shared subprocess execution boundary for agents and scripts."""

import os
import queue
import signal
import subprocess
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

from .core.models import ExecutionResult


# (argv, **popen_options) -> (process, cleanup); see ProcessRunner.run.
Launcher = Callable[..., Tuple[subprocess.Popen, Callable[[], None]]]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class ProcessControl:
    on_started: Optional[Callable[[int], None]] = None
    on_heartbeat: Optional[Callable[[], None]] = None
    is_cancel_requested: Optional[Callable[[], bool]] = None
    is_shutdown_requested: Optional[Callable[[], bool]] = None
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
        inherit_environment: bool = True,
        strict_output_encoding: bool = False,
        control: Optional[ProcessControl] = None,
        max_stdout_bytes: Optional[int] = None,
        max_stderr_bytes: Optional[int] = None,
        launcher: Optional[Launcher] = None,
    ) -> ExecutionResult:
        """Run ``argv``. ``launcher(argv, **popen_options)`` starts it instead
        of Popen and returns ``(process, cleanup)``; cleanup runs once the
        process is done, whatever the outcome (the agent box: its network).
        A launcher may raise to refuse the start; that propagates."""
        for name, limit in (
            ("max_stdout_bytes", max_stdout_bytes),
            ("max_stderr_bytes", max_stderr_bytes),
        ):
            if limit is not None and (isinstance(limit, bool) or limit <= 0):
                raise ValueError(f"{name} must be a positive integer")
        started_at = _utc_now()
        started = monotonic()
        if not isinstance(inherit_environment, bool):
            raise ValueError("inherit_environment must be a boolean")
        if not isinstance(strict_output_encoding, bool):
            raise ValueError("strict_output_encoding must be a boolean")
        env = dict(os.environ) if inherit_environment else {}
        if environment:
            env.update(environment)
        process = None
        cleanup: Optional[Callable[[], None]] = None
        popen_options: Dict[str, Any] = dict(
            cwd=Path(cwd).resolve() if cwd else None,
            env=env,
            shell=False,
            start_new_session=os.name == "posix",
            # Never inherit the caller's stdin: CLIs such as `codex exec`
            # read stdin to EOF when it is not a TTY, so an inherited open
            # pipe blocks the child until the run timeout.
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            if launcher is None:
                process = subprocess.Popen(list(argv), **popen_options)
            else:
                process, cleanup = launcher(list(argv), **popen_options)
            capture = _BoundedCapture(
                process,
                max_stdout_bytes=max_stdout_bytes,
                max_stderr_bytes=max_stderr_bytes,
                decode_errors=("strict" if strict_output_encoding else "replace"),
            )
            if control and control.on_started:
                try:
                    control.on_started(process.pid)
                except Exception as error:
                    _stop_process(process, control.cancel_grace_seconds)
                    stdout, stderr = capture.finish()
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
                capture.drain()
                if capture.exceeded_stream is not None:
                    _stop_process(
                        process, control.cancel_grace_seconds if control else 1.0
                    )
                    stdout, stderr = capture.finish()
                    return ExecutionResult(
                        success=False,
                        agent=actor,
                        exit_code=process.returncode,
                        stdout=stdout,
                        stderr=stderr,
                        error_type="output_limit",
                        started_at=started_at,
                        finished_at=_utc_now(),
                        duration_seconds=monotonic() - started,
                    )
                elapsed = monotonic() - started
                if timeout_seconds is not None and elapsed >= timeout_seconds:
                    _stop_process(
                        process,
                        control.cancel_grace_seconds if control else 1.0,
                    )
                    stdout, stderr = capture.finish()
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
                            _stop_process(process, control.cancel_grace_seconds)
                            stdout, stderr = capture.finish()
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
                            control.is_shutdown_requested
                            and control.is_shutdown_requested()
                        ):
                            _stop_process(process, control.cancel_grace_seconds)
                            stdout, stderr = capture.finish()
                            return ExecutionResult(
                                success=False,
                                agent=actor,
                                exit_code=process.returncode,
                                stdout=stdout,
                                stderr=stderr,
                                error_type="supervisor_shutdown",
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
                        _stop_process(process, control.cancel_grace_seconds)
                        stdout, _ = capture.finish()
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
                if process.poll() is not None and capture.closed:
                    break
                capture.wait(0.1)

            stdout, stderr = capture.finish()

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
        except UnicodeDecodeError:
            return ExecutionResult(
                success=False,
                agent=actor,
                exit_code=process.returncode if process is not None else None,
                stderr="Subprocess output is not valid UTF-8",
                error_type="invalid_encoding",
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
        finally:
            if cleanup is not None:
                cleanup()
def _terminate(process: subprocess.Popen, grace_seconds: float) -> tuple[str, str]:
    """Backward-compatible helper retained for external imports."""
    _stop_process(process, grace_seconds)
    return "", ""


def _stop_process(process: subprocess.Popen, grace_seconds: float) -> None:
    deadline = monotonic() + max(0.0, grace_seconds)
    _signal_process_tree(process, signal.SIGTERM)
    while _process_tree_alive(process) and monotonic() < deadline:
        process.poll()
        threading.Event().wait(0.05)
    if _process_tree_alive(process):
        _signal_process_tree(process, signal.SIGKILL)
    try:
        process.wait(timeout=max(1.0, grace_seconds))
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _signal_process_tree(process: subprocess.Popen, signum: int) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, signum)
        elif process.poll() is None:
            process.send_signal(signum)
    except ProcessLookupError:
        return


def _process_tree_alive(process: subprocess.Popen) -> bool:
    root_alive = process.poll() is None
    if os.name != "posix":
        return root_alive
    try:
        os.killpg(process.pid, 0)
        return True
    except ProcessLookupError:
        return root_alive
    except PermissionError:
        return True


class _BoundedCapture:
    """Drain both pipes concurrently while retaining only configured byte limits."""

    def __init__(
        self,
        process: subprocess.Popen,
        *,
        max_stdout_bytes: Optional[int],
        max_stderr_bytes: Optional[int],
        decode_errors: str = "replace",
    ) -> None:
        self.process = process
        self.limits = {
            "stdout": max_stdout_bytes,
            "stderr": max_stderr_bytes,
        }
        self.buffers = {"stdout": bytearray(), "stderr": bytearray()}
        self.totals = {"stdout": 0, "stderr": 0}
        self.completed = set()
        self.exceeded_stream: Optional[str] = None
        self.decode_errors = decode_errors
        self.messages: queue.Queue[tuple[str, Optional[bytes]]] = queue.Queue()
        self.threads = []
        for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
            thread = threading.Thread(
                target=self._read,
                args=(name, stream),
                name=f"virtuoso-capture-{name}",
                daemon=True,
            )
            thread.start()
            self.threads.append(thread)

    @property
    def closed(self) -> bool:
        return len(self.completed) == 2

    def _read(self, name, stream) -> None:
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                self.messages.put((name, chunk))
        finally:
            stream.close()
            self.messages.put((name, None))

    def _consume(self, name: str, chunk: Optional[bytes]) -> None:
        if chunk is None:
            self.completed.add(name)
            return
        self.totals[name] += len(chunk)
        limit = self.limits[name]
        remaining = len(chunk) if limit is None else max(0, limit - len(self.buffers[name]))
        if remaining:
            self.buffers[name].extend(chunk[:remaining])
        if limit is not None and self.totals[name] > limit and self.exceeded_stream is None:
            self.exceeded_stream = name

    def drain(self) -> None:
        while True:
            try:
                self._consume(*self.messages.get_nowait())
            except queue.Empty:
                return

    def wait(self, timeout: float) -> None:
        try:
            self._consume(*self.messages.get(timeout=timeout))
        except queue.Empty:
            return

    def finish(self) -> tuple[str, str]:
        for thread in self.threads:
            thread.join(timeout=2)
        self.drain()
        return tuple(
            bytes(self.buffers[name]).decode("utf-8", errors=self.decode_errors)
            for name in ("stdout", "stderr")
        )


def construct_with_runner(adapter, definition, runner):
    """``adapter(definition)``, with ``process_runner=runner`` when one is set
    and the adapter takes it (the boxed runner, virtuoso/boxed_runner.py)."""
    if runner is not None:
        import inspect

        try:
            parameters = inspect.signature(adapter).parameters
        except (TypeError, ValueError):
            parameters = {}
        if "process_runner" in parameters:
            return adapter(definition, process_runner=runner)
    return adapter(definition)
