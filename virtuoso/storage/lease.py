"""Renewable single-owner supervisor lease with atomic standby takeover."""

import json
import os
import socket
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .filesystem import atomic_write_json
from .locking import FileLock, LockOwnershipError
from .process_identity import ProcessMatch, compare_process_identity, get_process_identity


class LeaseOwnershipError(LockOwnershipError):
    pass


@dataclass(frozen=True)
class LeaseRecord:
    owner_id: str
    pid: int
    process_start_identity: Optional[str]
    hostname: str
    started_at: str
    heartbeat_at: str
    lease_expires_at: str
    token: str
    schema_version: int = 1

    @classmethod
    def from_dict(cls, payload):
        return cls(**payload)

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class LeaseAcquireResult:
    acquired: bool
    takeover: bool
    record: LeaseRecord


class SupervisorLease:
    def __init__(
        self,
        path: Path,
        *,
        owner_id: str,
        timeout_seconds: float,
        pid: Optional[int] = None,
    ) -> None:
        self.path = Path(path)
        self.guard_path = self.path.parent / "supervisor.lease.guard"
        self.owner_id = owner_id
        self.timeout_seconds = timeout_seconds
        self.pid = pid or os.getpid()
        identity = get_process_identity(self.pid)
        self.process_start_identity = identity.start_token if identity else None
        self.token = uuid.uuid4().hex
        self._owned = False

    @property
    def owned(self) -> bool:
        return self._owned

    def inspect(self) -> Optional[LeaseRecord]:
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                return LeaseRecord.from_dict(json.load(handle))
        except (FileNotFoundError, ValueError, TypeError, KeyError):
            return None

    def mark_lost(self) -> None:
        self._owned = False

    def try_acquire(self) -> LeaseAcquireResult:
        with self._guard():
            current = self.inspect()
            if current is not None and self.is_healthy(current):
                return LeaseAcquireResult(False, False, current)
            takeover = current is not None
            record = self._new_record()
            atomic_write_json(self.path, record.to_dict())
            self._owned = True
            return LeaseAcquireResult(True, takeover, record)

    def renew(self) -> LeaseRecord:
        with self._guard():
            current = self.inspect()
            if current is None or current.token != self.token:
                self._owned = False
                raise LeaseOwnershipError(f"Supervisor lease owner changed: {self.path}")
            now = datetime.now(timezone.utc)
            renewed = LeaseRecord(
                owner_id=current.owner_id,
                pid=current.pid,
                process_start_identity=current.process_start_identity,
                hostname=current.hostname,
                started_at=current.started_at,
                heartbeat_at=now.isoformat(),
                lease_expires_at=(
                    now + timedelta(seconds=self.timeout_seconds)
                ).isoformat(),
                token=current.token,
            )
            atomic_write_json(self.path, renewed.to_dict())
            return renewed

    def release(self) -> None:
        if not self._owned:
            return
        with self._guard():
            current = self.inspect()
            if current is None or current.token != self.token:
                self._owned = False
                raise LeaseOwnershipError(f"Supervisor lease owner changed: {self.path}")
            self.path.unlink()
            self._owned = False

    @staticmethod
    def is_healthy(record: LeaseRecord) -> bool:
        try:
            expiry = datetime.fromisoformat(record.lease_expires_at)
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
        except ValueError:
            return False
        if datetime.now(timezone.utc) >= expiry:
            return False
        match = compare_process_identity(record.pid, record.process_start_identity)
        return match not in {ProcessMatch.DEAD, ProcessMatch.MISMATCH}

    def _new_record(self) -> LeaseRecord:
        now = datetime.now(timezone.utc)
        return LeaseRecord(
            owner_id=self.owner_id,
            pid=self.pid,
            process_start_identity=self.process_start_identity,
            hostname=socket.gethostname(),
            started_at=now.isoformat(),
            heartbeat_at=now.isoformat(),
            lease_expires_at=(
                now + timedelta(seconds=self.timeout_seconds)
            ).isoformat(),
            token=self.token,
        )

    def _guard(self):
        return FileLock(
            self.guard_path,
            owner=f"supervisor-lease:{self.owner_id}",
            timeout_seconds=5,
            stale_after_seconds=max(5.0, self.timeout_seconds),
        )
