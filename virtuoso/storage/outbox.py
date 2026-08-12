"""Project-scoped durable event outbox with atomic record updates."""

import json
import re
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from virtuoso.core.models import Event

from .filesystem import atomic_create_json, atomic_write_json
from .locking import FileLock
from .project_store import ProjectBoundaryError, ProjectStore


EVENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class OutboxRecord:
    schema_version: int
    event_id: str
    event_name: str
    scope: str
    project: str
    task_id: str
    run_id: str
    agent: Optional[str]
    created_at: str
    payload: Dict[str, Any]
    delivery_status: str = "pending"
    delivery_attempts: int = 0
    last_attempt_at: Optional[str] = None
    delivered_at: Optional[str] = None
    last_error: Optional[str] = None
    critical_handlers_completed: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "OutboxRecord":
        accepted = {item.name for item in fields(cls)}
        values = {key: value for key, value in payload.items() if key in accepted}
        record = cls(**values)
        if record.schema_version != 1:
            raise ValueError(
                f"Unsupported outbox schema: {record.schema_version}"
            )
        if record.delivery_status not in {"pending", "delivered"}:
            raise ValueError(
                f"Invalid outbox delivery status: {record.delivery_status}"
            )
        return record

    def to_event(self) -> Event:
        return Event(
            self.event_name,
            self.created_at,
            self.project,
            task_id=self.task_id,
            agent=self.agent,
            payload=dict(self.payload),
            event_id=self.event_id,
        )


@dataclass(frozen=True)
class OutboxIssue:
    project: str
    path: Path
    record_type: str
    error: str


class OutboxStore:
    def __init__(self, project: ProjectStore) -> None:
        self.project = project
        self.root = project.ai_dir / "outbox"

    def create(self, record: OutboxRecord) -> OutboxRecord:
        path = self._record_path(record.event_id)
        self.root.mkdir(parents=True, exist_ok=True)
        if atomic_create_json(path, record.to_dict()):
            return record
        existing = self.get(record.event_id)
        if (
            existing.event_name != record.event_name
            or existing.project != record.project
            or existing.task_id != record.task_id
            or existing.run_id != record.run_id
        ):
            raise ValueError(
                f"Outbox event id collision: {record.event_id}"
            )
        return existing

    def get(self, event_id: str) -> OutboxRecord:
        path = self._record_path(event_id)
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ValueError(f"Outbox record must be an object: {path}")
        record = OutboxRecord.from_dict(payload)
        if record.event_id != event_id:
            raise ValueError(f"Outbox identity mismatch: {path}")
        return record

    def scan(self) -> Tuple[List[OutboxRecord], List[OutboxIssue]]:
        records: List[OutboxRecord] = []
        issues: List[OutboxIssue] = []
        if not self.root.is_dir():
            return records, issues
        for path in sorted(self.root.glob("*.json")):
            try:
                records.append(self.get(path.stem))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append(
                    OutboxIssue(
                        self.project.project_name,
                        path,
                        "outbox_event",
                        str(error) or error.__class__.__name__,
                    )
                )
        return records, issues

    def begin_delivery(self, event_id: str) -> Optional[OutboxRecord]:
        with self._event_lock(event_id, "begin-delivery"):
            record = self.get(event_id)
            if record.delivery_status == "delivered":
                return None
            record.delivery_attempts += 1
            record.last_attempt_at = _utc_now()
            record.last_error = None
            self._write(record)
            return record

    def mark_critical_completed(self, event_id: str) -> OutboxRecord:
        with self._event_lock(event_id, "critical-completed"):
            record = self.get(event_id)
            record.critical_handlers_completed = True
            self._write(record)
            return record

    def mark_failed(self, event_id: str, error: str) -> OutboxRecord:
        with self._event_lock(event_id, "delivery-failed"):
            record = self.get(event_id)
            if record.delivery_status != "delivered":
                record.last_error = (error or "Event delivery failed")[:1000]
                self._write(record)
            return record

    def mark_delivered(
        self, event_id: str, *, warning: Optional[str] = None
    ) -> OutboxRecord:
        with self._event_lock(event_id, "delivered"):
            record = self.get(event_id)
            if record.delivery_status != "delivered":
                record.delivery_status = "delivered"
                record.delivered_at = _utc_now()
                record.last_error = warning[:1000] if warning else None
                self._write(record)
            return record

    def _write(self, record: OutboxRecord) -> None:
        atomic_write_json(self._record_path(record.event_id), record.to_dict())

    def _record_path(self, event_id: str) -> Path:
        if not EVENT_ID_PATTERN.fullmatch(event_id):
            raise ProjectBoundaryError(f"Invalid event id: {event_id!r}")
        path = (self.root / f"{event_id}.json").resolve()
        try:
            path.relative_to(self.root.resolve())
        except ValueError as error:
            raise ProjectBoundaryError(
                f"Outbox path escapes project: {event_id!r}"
            ) from error
        return path

    def _event_lock(self, event_id: str, action: str) -> FileLock:
        safe = self._record_path(event_id).stem
        return FileLock(
            self.project.ai_dir / "locks" / f"outbox-{safe}.lock",
            owner=f"outbox:{action}",
            timeout_seconds=5,
            stale_after_seconds=300,
        )
