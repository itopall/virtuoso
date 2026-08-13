"""Append-only reviewer-selection decision history."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple

from virtuoso.core.reviewer_routing import ReviewerSelectionDecision
from .filesystem import atomic_create_json
from .project_store import ProjectBoundaryError, ProjectStore


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
HASH = re.compile(r"^[0-9a-f]{40,64}$")


@dataclass(frozen=True)
class ReviewerRoutingIssue:
    project: str
    path: Path
    record_type: str
    error: str


class ReviewerRoutingStore:
    def __init__(self, project: ProjectStore) -> None:
        self.project = project

    def create(self, decision: ReviewerSelectionDecision) -> ReviewerSelectionDecision:
        self._validate_record(decision)
        path = self._path(decision.task_id, decision.selection_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not atomic_create_json(path, decision.to_dict()):
            raise FileExistsError(decision.selection_id)
        return decision

    def get(self, task_id: str, selection_id: str) -> ReviewerSelectionDecision:
        path = self._path(task_id, selection_id)
        decision = ReviewerSelectionDecision.from_dict(
            json.loads(path.read_text(encoding="utf-8"))
        )
        if decision.task_id != task_id or decision.selection_id != selection_id:
            raise ValueError("Reviewer routing identity mismatch")
        self._validate_record(decision)
        return decision

    def scan(self, task_id: str) -> Tuple[List[ReviewerSelectionDecision], List[ReviewerRoutingIssue]]:
        root = self._root(task_id)
        if not root.is_dir():
            return [], []
        records, issues = [], []
        for path in sorted(root.glob("reviewer_routing_*.json")):
            try:
                records.append(self.get(task_id, path.stem))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append(
                    ReviewerRoutingIssue(
                        self.project.project_name,
                        path,
                        "reviewer_routing_state",
                        str(error) or error.__class__.__name__,
                    )
                )
        return sorted(records, key=lambda item: (item.created_at, item.selection_id)), issues

    def _root(self, task_id: str) -> Path:
        self._validate_id(task_id)
        return (self.project.tasks_dir / task_id / "reviewer-routing").resolve()

    def _path(self, task_id: str, selection_id: str) -> Path:
        self._validate_id(selection_id)
        root = self._root(task_id)
        path = (root / f"{selection_id}.json").resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise ProjectBoundaryError("Reviewer routing path escapes task") from error
        return path

    @staticmethod
    def _validate_id(value: str) -> None:
        if not SAFE_ID.fullmatch(value):
            raise ProjectBoundaryError(f"Invalid reviewer routing identity: {value!r}")

    def _validate_record(self, decision: ReviewerSelectionDecision) -> None:
        if decision.schema_version != 1 or decision.project != self.project.project_name:
            raise ValueError("Reviewer routing schema/project mismatch")
        self._validate_id(decision.task_id)
        self._validate_id(decision.workspace_id)
        self._validate_id(decision.selection_id)
        if not HASH.fullmatch(decision.snapshot_commit):
            raise ValueError("Reviewer routing snapshot hash is invalid")
        if decision.mode not in {"explicit", "automatic"}:
            raise ValueError("Reviewer routing mode is invalid")
