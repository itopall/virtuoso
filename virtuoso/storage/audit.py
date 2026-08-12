"""Append-only, backward-compatible project audit logging."""

import json
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from virtuoso.core.events import EventDispatcher
from virtuoso.core.models import Event

from .locking import FileLock


AUDIT_SCHEMA_VERSION = 1


class MalformedAuditLog(ValueError):
    pass


def _event_status(event: Event) -> Optional[str]:
    explicit = event.payload.get("status")
    if isinstance(explicit, str):
        return explicit
    if event.name == "task.created":
        return "queued"
    if event.name == "task.started":
        return "running"
    if event.name == "task.completed":
        return "succeeded"
    if event.name == "task.failed":
        return "failed"
    if event.name == "task.cancelled":
        return "cancelled"
    return None


class AuditLogger:
    def __init__(self, log_path: Path, project: str) -> None:
        self.log_path = Path(log_path)
        self.project = project
        self.lock_path = self.log_path.parent / "locks" / "audit.lock"

    def __call__(self, event: Event) -> Dict[str, Any]:
        record = {
            "schema_version": AUDIT_SCHEMA_VERSION,
            "event_id": event.event_id,
            "timestamp": event.timestamp,
            "event": event.name,
            "project": event.project or self.project,
            "task_id": event.task_id,
            "agent": event.agent,
            "status": _event_status(event),
            "payload": event.payload,
        }
        append_jsonl(
            self.log_path,
            record,
            lock_path=self.lock_path,
            dedupe_event_id=event.event_id,
        )
        return record

    def subscribe(self, dispatcher: EventDispatcher, event_names: Iterable[str]) -> None:
        for event_name in event_names:
            dispatcher.subscribe(
                event_name,
                self,
                critical=False,
                name="audit-jsonl",
            )


def append_jsonl(
    path: Path,
    record: Dict[str, Any],
    *,
    lock_path: Path,
    dedupe_event_id: Optional[str] = None,
) -> bool:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    with FileLock(
        lock_path,
        owner="audit-jsonl",
        timeout_seconds=5,
        stale_after_seconds=300,
    ):
        if dedupe_event_id and _contains_event_id(destination, dedupe_event_id):
            return False
        descriptor = os.open(
            str(destination), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600
        )
        try:
            written = os.write(descriptor, encoded)
            if written != len(encoded):
                raise OSError(f"Partial JSONL write: {written}/{len(encoded)} bytes")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return True


def _contains_event_id(path: Path, event_id: str) -> bool:
    if not path.exists():
        return False
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as error:
                raise MalformedAuditLog(
                    f"Malformed JSONL at {path}:{line_number}: {error.msg}"
                ) from error
            if payload.get("event_id") == event_id:
                return True
    return False


def read_audit_log(path: Path, *, project: Optional[str] = None) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    source = Path(path)
    if not source.exists():
        return records
    with source.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as error:
                raise MalformedAuditLog(
                    f"Malformed JSONL at {source}:{line_number}: {error.msg}"
                ) from error
            if payload.get("schema_version") == AUDIT_SCHEMA_VERSION:
                records.append(payload)
                continue
            records.append(
                {
                    "schema_version": 0,
                    "timestamp": payload.get("timestamp"),
                    "event": payload.get("event", "legacy.action"),
                    "project": project,
                    "task_id": None,
                    "agent": payload.get("agent"),
                    "status": payload.get("status"),
                    "payload": payload,
                }
            )
    return records
