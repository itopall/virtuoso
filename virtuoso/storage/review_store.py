"""Append-preserving durable review history."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from virtuoso.core.models import ReviewRecord, ReviewStatus

from .filesystem import atomic_create_json, atomic_write_json
from .locking import FileLock
from .project_store import ProjectBoundaryError, ProjectStore


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
TERMINAL = {
    ReviewStatus.ACCEPTED,
    ReviewStatus.REWORK_REQUESTED,
    ReviewStatus.REJECTED,
}


class InvalidReviewTransition(ValueError):
    pass


@dataclass(frozen=True)
class ReviewIssue:
    project: str
    path: Path
    record_type: str
    error: str


class ReviewStore:
    def __init__(self, project: ProjectStore) -> None:
        self.project = project

    def create(self, record: ReviewRecord) -> ReviewRecord:
        path = self._path(record.task_id, record.review_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not atomic_create_json(path, record.to_dict()):
            raise FileExistsError(record.review_id)
        return record

    def get(self, task_id: str, review_id: str) -> ReviewRecord:
        path = self._path(task_id, review_id)
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ValueError(f"Review record must be an object: {path}")
        record = ReviewRecord.from_dict(payload)
        if record.schema_version != 1:
            raise ValueError(f"Unsupported review schema: {record.schema_version}")
        if record.task_id != task_id or record.review_id != review_id:
            raise ValueError(f"Review identity mismatch: {path}")
        if record.advisory_suggestion_id is not None:
            self._validate(record.advisory_suggestion_id)
        return record

    def decide(self, record: ReviewRecord, status: ReviewStatus) -> ReviewRecord:
        with self._lock(record.review_id):
            current = self.get(record.task_id, record.review_id)
            if current.status == status and current.decision == record.decision:
                return current
            if current.status in TERMINAL:
                raise InvalidReviewTransition(
                    f"Review already finalized as {current.status.value}"
                )
            if current.status not in {ReviewStatus.PENDING, ReviewStatus.IN_REVIEW}:
                raise InvalidReviewTransition(
                    f"Cannot decide review from {current.status.value}"
                )
            atomic_write_json(
                self._path(record.task_id, record.review_id), record.to_dict()
            )
            return record

    def attach_snapshot(
        self,
        task_id: str,
        review_id: str,
        commit: str,
        snapshot_fingerprint: Optional[str] = None,
    ) -> ReviewRecord:
        with self._lock(review_id):
            current = self.get(task_id, review_id)
            if current.status in TERMINAL:
                if current.snapshot_commit == commit:
                    return current
                raise InvalidReviewTransition("Cannot change snapshot after decision")
            current.snapshot_commit = commit
            if snapshot_fingerprint is not None:
                current.snapshot_fingerprint = snapshot_fingerprint
            atomic_write_json(self._path(task_id, review_id), current.to_dict())
            return current

    def attach_validation(
        self,
        task_id: str,
        review_id: str,
        validation_id: str,
        validation_summary: str,
    ) -> ReviewRecord:
        with self._lock(review_id):
            current = self.get(task_id, review_id)
            if current.status not in {ReviewStatus.PENDING, ReviewStatus.IN_REVIEW}:
                raise InvalidReviewTransition("Cannot revalidate a finalized review")
            if current.snapshot_commit:
                raise InvalidReviewTransition("Cannot revalidate after snapshot")
            current.validation_id = validation_id
            current.validation_summary = validation_summary
            atomic_write_json(self._path(task_id, review_id), current.to_dict())
            return current

    def scan(self, task_id: str) -> Tuple[List[ReviewRecord], List[ReviewIssue]]:
        root = self._root(task_id)
        records, issues = [], []
        if not root.is_dir():
            return records, issues
        for path in sorted(root.glob("review_*.json")):
            try:
                records.append(self.get(task_id, path.stem))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append(
                    ReviewIssue(
                        self.project.project_name,
                        path,
                        "review_state",
                        str(error) or error.__class__.__name__,
                    )
                )
        return records, issues

    def _root(self, task_id: str) -> Path:
        self._validate(task_id)
        return (self.project.tasks_dir / task_id / "reviews").resolve()

    def _path(self, task_id: str, review_id: str) -> Path:
        self._validate(review_id)
        root = self._root(task_id)
        path = (root / f"{review_id}.json").resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise ProjectBoundaryError("Review path escapes task") from error
        return path

    @staticmethod
    def _validate(value: str) -> None:
        if not SAFE_ID.fullmatch(value):
            raise ProjectBoundaryError(f"Invalid review identity: {value!r}")

    def _lock(self, review_id: str) -> FileLock:
        return FileLock(
            self.project.ai_dir / "locks" / f"review-{review_id}.lock",
            owner="review:decision",
            timeout_seconds=5,
            stale_after_seconds=300,
        )
