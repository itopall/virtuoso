"""Projects-root operational state, separate from project `.ai` history."""

import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .audit import append_jsonl
from .filesystem import atomic_write_json
from .locking import FileLock

RESOLUTION_FIELDS = ("resolved_at", "resolved_by", "resolution_reason")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RuntimeStore:
    def __init__(self, projects_root: Path) -> None:
        self.root = Path(projects_root) / ".virtuoso"
        self.health_path = self.root / "supervisor.json"
        self.lease_path = self.root / "supervisor.lease"
        self.audit_path = self.root / "audit.jsonl"
        self.audit_lock_path = self.root / "audit.lock"
        self.issues_path = self.root / "issues.json"
        self.issues_lock_path = self.root / "issues.lock"

    def write_health(self, payload: Dict[str, Any]) -> None:
        record = {"schema_version": 1, **payload}
        atomic_write_json(self.health_path, record)

    def read_health(self) -> Dict[str, Any]:
        try:
            with self.health_path.open("r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError, TypeError):
            return {
                "schema_version": 1,
                "state": "offline",
                "owner_id": None,
                "pid": None,
                "started_at": None,
                "heartbeat_at": None,
                "lease_expires_at": None,
                "active_task_id": None,
                "active_run_id": None,
                "active_task_ids": [],
                "active_run_ids": [],
                "active_task_count": 0,
                "max_parallel_tasks": 1,
                "last_error": None,
            }

    def append_event(
        self,
        event: str,
        *,
        owner_id: Optional[str],
        payload: Optional[Dict[str, Any]] = None,
        event_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        record = {
            "schema_version": 1,
            "event_id": event_id or f"event_{uuid.uuid4().hex}",
            "timestamp": utc_now(),
            "event": event,
            "owner_id": owner_id,
            "payload": payload or {},
        }
        append_jsonl(self.audit_path, record, lock_path=self.audit_lock_path)
        return record

    def read_events(self) -> List[Dict[str, Any]]:
        return self.scan_events()[0]

    def scan_events(self):
        if not self.audit_path.exists():
            return [], []
        records = []
        issues = []
        with self.audit_path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                    if not isinstance(value, dict) or value.get("schema_version") != 1:
                        raise ValueError("runtime_event_schema_invalid")
                    records.append(value)
                except (ValueError, TypeError) as error:
                    digest = hashlib.sha256(line.encode("utf-8", errors="replace")).hexdigest()[:16]
                    issues.append({
                        "schema_version": 1,
                        "issue_id": f"runtime_event_{line_number}_{digest}",
                        "record_type": "runtime_event",
                        "path": self.audit_path.name,
                        "line": line_number,
                        "error": str(error)[:200],
                        "source_record_mutated": False,
                    })
        return records, issues

    def record_issue(
        self,
        *,
        project: str,
        path: str,
        record_type: str,
        error: str,
    ) -> Dict[str, Any]:
        now = utc_now()
        key = f"{project}:{record_type}:{path}"
        with FileLock(
            self.issues_lock_path,
            owner="runtime-issues",
            timeout_seconds=5,
            stale_after_seconds=300,
        ):
            issues = self._read_issues_unlocked()
            existing = next((item for item in issues if item["key"] == key), None)
            if existing is None:
                existing = {
                    "schema_version": 1,
                    "issue_id": f"issue_{uuid.uuid4().hex}",
                    "key": key,
                    "project": project,
                    "path": path,
                    "record_type": record_type,
                    "error": error[:1000],
                    "first_seen_at": now,
                    "last_seen_at": now,
                }
                issues.append(existing)
            else:
                existing["error"] = error[:1000]
                existing["last_seen_at"] = now
                # A recurrence reopens a resolved issue (ADR 0033).
                for field in RESOLUTION_FIELDS:
                    existing.pop(field, None)
            atomic_write_json(self.issues_path, issues)
            return dict(existing)

    def resolve_issue(
        self,
        issue_id: str,
        *,
        resolved_by: str,
        reason: str,
    ) -> Dict[str, Any]:
        """Mark an issue resolved; the record is kept and reopens if it recurs."""
        reason = reason.strip()
        if not reason:
            raise ValueError("A resolution reason is required")
        with FileLock(
            self.issues_lock_path,
            owner="runtime-issues",
            timeout_seconds=5,
            stale_after_seconds=300,
        ):
            issues = self._read_issues_unlocked()
            existing = next((item for item in issues if item.get("issue_id") == issue_id), None)
            if existing is None:
                raise KeyError(issue_id)
            existing["resolved_at"] = utc_now()
            existing["resolved_by"] = resolved_by
            existing["resolution_reason"] = reason[:2000]
            atomic_write_json(self.issues_path, issues)
            return dict(existing)

    def read_issues(self) -> List[Dict[str, Any]]:
        return self._read_issues_unlocked()

    def read_open_issues(self) -> List[Dict[str, Any]]:
        return [item for item in self._read_issues_unlocked() if not item.get("resolved_at")]

    def _read_issues_unlocked(self) -> List[Dict[str, Any]]:
        try:
            with self.issues_path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            return payload if isinstance(payload, list) else []
        except (OSError, ValueError, TypeError):
            return []
