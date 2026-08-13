"""Append-only requirement suggestions and operator decision history."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple

from virtuoso.core.analyzer import (
    RequirementSuggestion,
    RequirementSuggestionDecision,
    SuggestionStatus,
)

from .filesystem import atomic_create_json
from .project_store import ProjectBoundaryError, ProjectStore


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
FINGERPRINT = re.compile(r"^sha256:[a-f0-9]{64}$")


@dataclass(frozen=True)
class SuggestionIssue:
    project: str
    path: Path
    record_type: str
    error: str


class SuggestionStore:
    def __init__(self, project: ProjectStore) -> None:
        self.project = project

    def create(self, record: RequirementSuggestion) -> RequirementSuggestion:
        self._validate_suggestion(record)
        path = self._suggestion_path(record.task_id, record.suggestion_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not atomic_create_json(path, record.to_dict()):
            raise FileExistsError(record.suggestion_id)
        return record

    def decide(
        self, record: RequirementSuggestionDecision
    ) -> RequirementSuggestionDecision:
        self._validate_decision(record)
        self.get(record.task_id, record.suggestion_id)
        path = self._decision_path(record.task_id, record.decision_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not atomic_create_json(path, record.to_dict()):
            raise FileExistsError(record.decision_id)
        return record

    def get(self, task_id: str, suggestion_id: str) -> RequirementSuggestion:
        path = self._suggestion_path(task_id, suggestion_id)
        with path.open("r", encoding="utf-8") as handle:
            record = RequirementSuggestion.from_dict(json.load(handle))
        if record.task_id != task_id or record.suggestion_id != suggestion_id:
            raise ValueError("Suggestion identity mismatch")
        self._validate_suggestion(record)
        return record

    def get_decision(
        self, task_id: str, decision_id: str
    ) -> RequirementSuggestionDecision:
        path = self._decision_path(task_id, decision_id)
        with path.open("r", encoding="utf-8") as handle:
            record = RequirementSuggestionDecision.from_dict(json.load(handle))
        if record.task_id != task_id or record.decision_id != decision_id:
            raise ValueError("Suggestion decision identity mismatch")
        self._validate_decision(record)
        return record

    def scan(
        self, task_id: str
    ) -> Tuple[
        List[RequirementSuggestion],
        List[RequirementSuggestionDecision],
        List[SuggestionIssue],
    ]:
        root = self._root(task_id)
        if not root.is_dir():
            return [], [], []
        suggestions, decisions, issues = [], [], []
        for path in sorted(root.glob("suggestion_*.json")):
            try:
                suggestions.append(self.get(task_id, path.stem))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append(self._issue(path, "requirement_suggestion", error))
        decisions_root = root / "decisions"
        if decisions_root.is_dir():
            for path in sorted(decisions_root.glob("decision_*.json")):
                try:
                    decisions.append(self.get_decision(task_id, path.stem))
                except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                    issues.append(self._issue(path, "suggestion_decision", error))
        suggestions.sort(key=lambda item: (item.created_at, item.suggestion_id))
        decisions.sort(key=lambda item: (item.decided_at, item.decision_id))
        return suggestions, decisions, issues

    def _root(self, task_id: str) -> Path:
        self._validate_id(task_id)
        return (self.project.tasks_dir / task_id / "suggestions").resolve()

    def _suggestion_path(self, task_id: str, suggestion_id: str) -> Path:
        self._validate_id(suggestion_id)
        return self._contained(self._root(task_id), f"{suggestion_id}.json")

    def _decision_path(self, task_id: str, decision_id: str) -> Path:
        self._validate_id(decision_id)
        return self._contained(self._root(task_id) / "decisions", f"{decision_id}.json")

    @staticmethod
    def _contained(root: Path, name: str) -> Path:
        path = (root / name).resolve()
        try:
            path.relative_to(root.resolve())
        except ValueError as error:
            raise ProjectBoundaryError("Suggestion path escapes task") from error
        return path

    @staticmethod
    def _validate_id(value: str) -> None:
        if not SAFE_ID.fullmatch(value):
            raise ProjectBoundaryError(f"Invalid suggestion identity: {value!r}")

    def _validate_suggestion(self, record: RequirementSuggestion) -> None:
        if record.schema_version != 1 or record.project != self.project.project_name:
            raise ValueError("Suggestion schema/project mismatch")
        self._validate_id(record.suggestion_id)
        self._validate_id(record.task_id)
        if not FINGERPRINT.fullmatch(record.source_task_fingerprint):
            raise ValueError("Suggestion source fingerprint is invalid")
        if record.status not in {SuggestionStatus.GENERATED, SuggestionStatus.FAILED}:
            raise ValueError("Original suggestion status must be generated or failed")
        if record.status == SuggestionStatus.GENERATED and record.failure_reason:
            raise ValueError("Generated suggestion cannot contain failure_reason")
        if record.status == SuggestionStatus.FAILED and not record.failure_reason:
            raise ValueError("Failed suggestion requires failure_reason")
        if not 0.0 <= record.confidence <= 1.0:
            raise ValueError("Suggestion confidence is out of range")
        if not record.reason or len(record.reason) > 2000:
            raise ValueError("Suggestion reason is invalid")
        if set(record.suggested_required_capabilities).intersection(
            record.suggested_preferred_capabilities
        ):
            raise ValueError("Suggestion capability sets overlap")

    def _validate_decision(self, record: RequirementSuggestionDecision) -> None:
        if record.schema_version != 1 or record.project != self.project.project_name:
            raise ValueError("Suggestion decision schema/project mismatch")
        self._validate_id(record.decision_id)
        self._validate_id(record.suggestion_id)
        self._validate_id(record.task_id)
        if record.status not in {
            SuggestionStatus.ACCEPTED,
            SuggestionStatus.MODIFIED,
            SuggestionStatus.REJECTED,
        }:
            raise ValueError("Invalid suggestion decision status")
        if set(record.required_capabilities).intersection(record.preferred_capabilities):
            raise ValueError("Decision capability sets overlap")
        if len(record.reason) > 2000:
            raise ValueError("Suggestion decision reason is too long")

    def _issue(self, path: Path, record_type: str, error: Exception) -> SuggestionIssue:
        return SuggestionIssue(
            self.project.project_name,
            path,
            record_type,
            str(error) or error.__class__.__name__,
        )
