"""Portable lock-file coordination using atomic create and owner metadata."""

import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


class LockTimeoutError(TimeoutError):
    pass


class LockOwnershipError(RuntimeError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _process_is_alive(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class FileLock:
    def __init__(
        self,
        path: Path,
        *,
        owner: str,
        timeout_seconds: float = 5.0,
        stale_after_seconds: float = 3600.0,
        poll_seconds: float = 0.05,
    ) -> None:
        self.path = Path(path)
        self.owner = owner
        self.timeout_seconds = timeout_seconds
        self.stale_after_seconds = stale_after_seconds
        self.poll_seconds = poll_seconds
        self.token = uuid.uuid4().hex
        self._acquired = False

    def acquire(self) -> "FileLock":
        deadline = time.monotonic() + self.timeout_seconds
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "owner": self.owner,
            "pid": os.getpid(),
            "timestamp": _utc_now(),
            "token": self.token,
        }
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")

        while True:
            try:
                descriptor = os.open(
                    str(self.path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
            except FileExistsError:
                if self._recover_stale_lock():
                    continue
                if time.monotonic() >= deadline:
                    raise LockTimeoutError(f"Timed out waiting for lock: {self.path}")
                time.sleep(self.poll_seconds)
                continue
            try:
                os.write(descriptor, encoded)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            self._acquired = True
            return self

    def _recover_stale_lock(self) -> bool:
        original = None
        try:
            original = self.path.read_text(encoding="utf-8")
            payload = json.loads(original)
            timestamp = datetime.fromisoformat(payload["timestamp"])
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - timestamp).total_seconds()
            stale = age > self.stale_after_seconds and not _process_is_alive(
                payload.get("pid")
            )
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            try:
                age = time.time() - self.path.stat().st_mtime
            except OSError:
                return False
            stale = age > self.stale_after_seconds

        if not stale:
            return False
        try:
            if original is not None and self.path.read_text(encoding="utf-8") != original:
                return False
            self.path.unlink()
        except FileNotFoundError:
            pass
        return True

    def release(self) -> None:
        if not self._acquired:
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise LockOwnershipError(f"Cannot verify lock ownership: {self.path}") from error
        if payload.get("token") != self.token:
            raise LockOwnershipError(f"Lock owner changed: {self.path}")
        self.path.unlink()
        self._acquired = False

    def __enter__(self) -> "FileLock":
        return self.acquire()

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.release()


class LockManager:
    def __init__(self, ai_dir: Path) -> None:
        self.lock_root = Path(ai_dir) / "locks"

    def project_lock(
        self,
        *,
        owner: str,
        timeout_seconds: float = 5.0,
        stale_after_seconds: float = 3600.0,
    ) -> FileLock:
        return FileLock(
            self.lock_root / "project.lock",
            owner=owner,
            timeout_seconds=timeout_seconds,
            stale_after_seconds=stale_after_seconds,
        )

    def task_lock(
        self,
        task_id: str,
        *,
        owner: str,
        timeout_seconds: float = 5.0,
        stale_after_seconds: float = 3600.0,
    ) -> FileLock:
        safe_id = "".join(
            character if character.isalnum() or character in "_.-" else "_"
            for character in task_id
        )
        if not safe_id:
            raise ValueError("Task id must not be empty")
        return FileLock(
            self.lock_root / f"task-{safe_id}.lock",
            owner=owner,
            timeout_seconds=timeout_seconds,
            stale_after_seconds=stale_after_seconds,
        )
