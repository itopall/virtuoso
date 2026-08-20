"""Durable global pilot release records and exact activation journal."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from virtuoso.core.pilot_release import (
    PilotReleaseOperation,
    PilotReleasePointer,
    PilotReleaseRecord,
)

from .filesystem import atomic_create_json, atomic_write_json
from .locking import FileLock


@dataclass(frozen=True)
class PilotReleaseStoreIssue:
    path: Path
    record_type: str
    error: str


class PilotReleaseStore:
    def __init__(self, projects_root: Path) -> None:
        self.root = Path(projects_root) / ".virtuoso" / "pilot"
        self.releases_root = self.root / "releases"
        self.pointer_path = self.root / "current-release.json"
        self.operations_root = self.root / "release-operations"
        self.lock_path = self.root / "release.lock"

    def lock(self, operation: str):
        return FileLock(
            self.lock_path,
            owner=f"pilot-release:{operation}",
            timeout_seconds=10,
            stale_after_seconds=600,
        )

    def write_release(self, record: PilotReleaseRecord) -> PilotReleaseRecord:
        path = self._release_path(record.release_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, record.to_dict())
        return record

    def get_release(self, release_id: str) -> PilotReleaseRecord:
        path = self._release_path(release_id)
        return PilotReleaseRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def releases(self):
        values, issues = [], []
        if not self.releases_root.is_dir():
            return values, issues
        for path in sorted(self.releases_root.glob("release_*.json")):
            try:
                values.append(
                    PilotReleaseRecord.from_dict(
                        json.loads(path.read_text(encoding="utf-8"))
                    )
                )
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append(
                    PilotReleaseStoreIssue(path, "pilot_release", str(error))
                )
        return values, issues

    def write_pointer(self, pointer: PilotReleasePointer) -> PilotReleasePointer:
        atomic_write_json(self.pointer_path, pointer.to_dict())
        return pointer

    def pointer(self):
        if not self.pointer_path.exists():
            return None
        return PilotReleasePointer.from_dict(
            json.loads(self.pointer_path.read_text(encoding="utf-8"))
        )

    def start_operation(self, operation: PilotReleaseOperation) -> PilotReleaseOperation:
        path = self._operation_path(operation.operation_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not atomic_create_json(path, operation.to_dict()):
            existing = self.get_operation(operation.operation_id)
            if (
                existing.operation_type != operation.operation_type
                or existing.release_id != operation.release_id
                or dict(existing.intent) != dict(operation.intent)
            ):
                raise ValueError("pilot_release_operation_ambiguous")
        return self.get_operation(operation.operation_id)

    def commit_operation(self, operation_id: str, committed_at: str):
        operation = self.get_operation(operation_id)
        commit_path = self._operation_path(operation_id).with_name("commit.json")
        payload = {
            "schema_version": 1,
            "operation_id": operation_id,
            "committed_at": committed_at,
            "status": "committed",
        }
        if not atomic_create_json(commit_path, payload):
            existing = json.loads(commit_path.read_text(encoding="utf-8"))
            if (
                set(existing) != set(payload)
                or existing.get("schema_version") != 1
                or existing.get("operation_id") != operation_id
                or existing.get("status") != "committed"
                or not existing.get("committed_at")
            ):
                raise ValueError("pilot_release_operation_commit_ambiguous")
            committed_at = existing["committed_at"]
        return PilotReleaseOperation.from_dict(
            {**operation.to_dict(), "committed_at": committed_at, "status": "committed"}
        )

    def get_operation(self, operation_id: str) -> PilotReleaseOperation:
        path = self._operation_path(operation_id)
        raw = json.loads(path.read_text(encoding="utf-8"))
        commit_path = path.with_name("commit.json")
        if commit_path.exists():
            commit = json.loads(commit_path.read_text(encoding="utf-8"))
            if (
                set(commit) != {"schema_version", "operation_id", "committed_at", "status"}
                or commit.get("schema_version") != 1
                or commit.get("operation_id") != operation_id
                or commit.get("status") != "committed"
                or not commit.get("committed_at")
            ):
                raise ValueError("pilot_release_operation_commit_invalid")
            raw.update(
                {"committed_at": commit["committed_at"], "status": "committed"}
            )
        return PilotReleaseOperation.from_dict(raw)

    def operations(self):
        values, issues = [], []
        if not self.operations_root.is_dir():
            return values, issues
        for root in sorted(self.operations_root.glob("operation_*/")):
            try:
                values.append(self.get_operation(root.name))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append(
                    PilotReleaseStoreIssue(
                        root, "pilot_release_operation", str(error)
                    )
                )
        return values, issues

    def _release_path(self, release_id: str) -> Path:
        if not release_id.startswith("release_"):
            raise ValueError("pilot_release_id_invalid")
        path = self.releases_root / f"{release_id}.json"
        if path.parent != self.releases_root:
            raise ValueError("pilot_release_path_invalid")
        return path

    def _operation_path(self, operation_id: str) -> Path:
        if not operation_id.startswith("operation_"):
            raise ValueError("pilot_release_operation_id_invalid")
        root = self.operations_root / operation_id
        if root.parent != self.operations_root:
            raise ValueError("pilot_release_operation_path_invalid")
        return root / "intent.json"
