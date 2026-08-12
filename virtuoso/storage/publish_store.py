"""Append-preserving durable publish proposal history."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple

from virtuoso.core.models import PublishRecord, PublishStatus

from .filesystem import atomic_create_json, atomic_write_json
from .locking import FileLock
from .project_store import ProjectBoundaryError, ProjectStore


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
ALLOWED_TRANSITIONS = {
    PublishStatus.PROPOSED: {
        PublishStatus.CHECKING,
        PublishStatus.CANCELLED,
    },
    PublishStatus.CHECKING: {
        PublishStatus.CHECKING,
        PublishStatus.READY,
        PublishStatus.CONFLICTED,
        PublishStatus.VALIDATION_FAILED,
        PublishStatus.FAILED,
    },
    PublishStatus.READY: {
        PublishStatus.CHECKING,
        PublishStatus.AUTHORIZED,
        PublishStatus.CANCELLED,
    },
    PublishStatus.CONFLICTED: {
        PublishStatus.CHECKING,
        PublishStatus.CANCELLED,
    },
    PublishStatus.VALIDATION_FAILED: {
        PublishStatus.CHECKING,
        PublishStatus.CANCELLED,
    },
    PublishStatus.AUTHORIZED: {
        PublishStatus.PUBLISHED,
        PublishStatus.FAILED,
    },
    PublishStatus.FAILED: {
        PublishStatus.CHECKING,
        PublishStatus.CANCELLED,
    },
    PublishStatus.PUBLISHED: set(),
    PublishStatus.CANCELLED: set(),
}


class InvalidPublishTransition(ValueError):
    pass


@dataclass(frozen=True)
class PublishIssue:
    project: str
    path: Path
    record_type: str
    error: str


class PublishStore:
    def __init__(self, project: ProjectStore) -> None:
        self.project = project

    def create(self, record: PublishRecord) -> PublishRecord:
        path = self._path(record.task_id, record.publish_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not atomic_create_json(path, record.to_dict()):
            raise FileExistsError(record.publish_id)
        return record

    def get(self, task_id: str, publish_id: str) -> PublishRecord:
        path = self._path(task_id, publish_id)
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ValueError(f"Publish record must be an object: {path}")
        record = PublishRecord.from_dict(payload)
        if record.schema_version != 1:
            raise ValueError(f"Unsupported publish schema: {record.schema_version}")
        if record.task_id != task_id or record.publish_id != publish_id:
            raise ValueError(f"Publish identity mismatch: {path}")
        return record

    def update(self, record: PublishRecord) -> PublishRecord:
        with self._lock(record.publish_id, "update"):
            current = self.get(record.task_id, record.publish_id)
            if (
                current.snapshot_commit != record.snapshot_commit
                or current.review_id != record.review_id
                or current.workspace_id != record.workspace_id
                or current.source_branch != record.source_branch
                or current.target_branch != record.target_branch
            ):
                raise InvalidPublishTransition("Publish source and target are immutable")
            if record.status != current.status and record.status not in ALLOWED_TRANSITIONS[current.status]:
                raise InvalidPublishTransition(
                    f"Cannot transition publish from {current.status.value} "
                    f"to {record.status.value}"
                )
            atomic_write_json(
                self._path(record.task_id, record.publish_id), record.to_dict()
            )
        return record

    def scan(self, task_id: str) -> Tuple[List[PublishRecord], List[PublishIssue]]:
        root = self._root(task_id)
        records: List[PublishRecord] = []
        issues: List[PublishIssue] = []
        if not root.is_dir():
            return records, issues
        for path in sorted(root.glob("publish_*.json")):
            try:
                records.append(self.get(task_id, path.stem))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append(
                    PublishIssue(
                        self.project.project_name,
                        path,
                        "publish_state",
                        str(error) or error.__class__.__name__,
                    )
                )
        return records, issues

    def scan_all(self) -> Tuple[List[PublishRecord], List[PublishIssue]]:
        records: List[PublishRecord] = []
        issues: List[PublishIssue] = []
        for root in sorted(self.project.tasks_dir.glob("*/publishes")):
            selected, selected_issues = self.scan(root.parent.name)
            records.extend(selected)
            issues.extend(selected_issues)
        return records, issues

    def operation_lock(self, publish_id: str) -> FileLock:
        self._validate(publish_id)
        return FileLock(
            self.project.ai_dir / "locks" / f"publish-operation-{publish_id}.lock",
            owner=f"publish:operation:{publish_id}",
            timeout_seconds=30,
            stale_after_seconds=300,
        )

    def _root(self, task_id: str) -> Path:
        self._validate(task_id)
        return (self.project.tasks_dir / task_id / "publishes").resolve()

    def _path(self, task_id: str, publish_id: str) -> Path:
        self._validate(publish_id)
        root = self._root(task_id)
        path = (root / f"{publish_id}.json").resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise ProjectBoundaryError("Publish path escapes task") from error
        return path

    @staticmethod
    def _validate(value: str) -> None:
        if not SAFE_ID.fullmatch(value):
            raise ProjectBoundaryError(f"Invalid publish identity: {value!r}")

    def _lock(self, publish_id: str, action: str) -> FileLock:
        return FileLock(
            self.project.ai_dir / "locks" / f"publish-{publish_id}.lock",
            owner=f"publish:{action}",
            timeout_seconds=5,
            stale_after_seconds=300,
        )
