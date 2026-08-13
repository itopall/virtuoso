"""Append-only snapshot-bound advisory review suggestion history."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple

from virtuoso.core.advisory_review import AdvisoryReviewStatus, ReviewSuggestion
from .filesystem import atomic_create_json
from .project_store import ProjectBoundaryError, ProjectStore


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
HASH = re.compile(r"^[0-9a-f]{40,64}$")
FINGERPRINT = re.compile(r"^sha256:[0-9a-f]{64}$")


@dataclass(frozen=True)
class AdvisoryReviewIssue:
    project: str
    path: Path
    record_type: str
    error: str


class AdvisoryReviewStore:
    def __init__(self, project: ProjectStore) -> None:
        self.project = project

    def create(self, record: ReviewSuggestion) -> ReviewSuggestion:
        self._validate_record(record)
        path = self._path(record.task_id, record.suggestion_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not atomic_create_json(path, record.to_dict()):
            raise FileExistsError(record.suggestion_id)
        return record

    def get(self, task_id: str, suggestion_id: str) -> ReviewSuggestion:
        path = self._path(task_id, suggestion_id)
        with path.open("r", encoding="utf-8") as handle:
            record = ReviewSuggestion.from_dict(json.load(handle))
        if record.task_id != task_id or record.suggestion_id != suggestion_id:
            raise ValueError("Advisory review identity mismatch")
        self._validate_record(record)
        return record

    def scan(self, task_id: str) -> Tuple[List[ReviewSuggestion], List[AdvisoryReviewIssue]]:
        root = self._root(task_id)
        if not root.is_dir():
            return [], []
        records, issues = [], []
        for path in sorted(root.glob("review_suggestion_*.json")):
            try:
                records.append(self.get(task_id, path.stem))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append(
                    AdvisoryReviewIssue(
                        self.project.project_name,
                        path,
                        "advisory_review_suggestion",
                        str(error) or error.__class__.__name__,
                    )
                )
        return sorted(records, key=lambda item: (item.created_at, item.suggestion_id)), issues

    def _root(self, task_id: str) -> Path:
        self._validate_id(task_id)
        return (self.project.tasks_dir / task_id / "review_suggestions").resolve()

    def _path(self, task_id: str, suggestion_id: str) -> Path:
        self._validate_id(suggestion_id)
        root = self._root(task_id)
        path = (root / f"{suggestion_id}.json").resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise ProjectBoundaryError("Advisory review path escapes task") from error
        return path

    @staticmethod
    def _validate_id(value: str) -> None:
        if not SAFE_ID.fullmatch(value):
            raise ProjectBoundaryError(f"Invalid advisory review identity: {value!r}")

    def _validate_record(self, record: ReviewSuggestion) -> None:
        if record.schema_version != 1 or record.project != self.project.project_name:
            raise ValueError("Advisory review schema/project mismatch")
        self._validate_id(record.task_id)
        self._validate_id(record.suggestion_id)
        self._validate_id(record.workspace_id)
        if record.reviewer_selection_id:
            self._validate_id(record.reviewer_selection_id)
        if record.reviewer_selection_mode not in {None, "explicit", "automatic"}:
            raise ValueError("Advisory reviewer selection mode is invalid")
        if not HASH.fullmatch(record.snapshot_commit):
            raise ValueError("Advisory review snapshot hash is invalid")
        if not FINGERPRINT.fullmatch(record.source_fingerprint):
            raise ValueError("Advisory review fingerprint is invalid")
        if record.status == AdvisoryReviewStatus.GENERATED and record.failure_reason:
            raise ValueError("Generated advisory review cannot have a failure")
        if record.status == AdvisoryReviewStatus.FAILED and not record.failure_reason:
            raise ValueError("Failed advisory review requires a reason")
