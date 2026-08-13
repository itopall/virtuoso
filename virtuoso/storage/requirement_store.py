"""Append-only project-local resolved task requirement history."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple

from virtuoso.core.requirements import ResolvedTaskRequirements

from .filesystem import atomic_create_json
from .project_store import ProjectBoundaryError, ProjectStore


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


@dataclass(frozen=True)
class RequirementIssue:
    project: str
    path: Path
    record_type: str
    error: str


class RequirementStore:
    def __init__(self, project: ProjectStore) -> None:
        self.project = project

    def create(self, record: ResolvedTaskRequirements) -> ResolvedTaskRequirements:
        self._validate_record(record)
        path = self._path(record.task_id, record.resolution_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not atomic_create_json(path, record.to_dict()):
            raise FileExistsError(record.resolution_id)
        return record

    def get(self, task_id: str, resolution_id: str) -> ResolvedTaskRequirements:
        path = self._path(task_id, resolution_id)
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        record = ResolvedTaskRequirements.from_dict(payload)
        if record.schema_version != 1:
            raise ValueError(f"Unsupported requirement schema: {record.schema_version}")
        if record.task_id != task_id or record.resolution_id != resolution_id:
            raise ValueError(f"Requirement identity mismatch: {path}")
        self._validate_record(record)
        return record

    def scan(self, task_id: str) -> Tuple[List[ResolvedTaskRequirements], List[RequirementIssue]]:
        root = self._root(task_id)
        if not root.is_dir():
            return [], []
        records, issues = [], []
        for path in sorted(root.glob("requirement_*.json")):
            try:
                records.append(self.get(task_id, path.stem))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append(
                    RequirementIssue(
                        self.project.project_name,
                        path,
                        "requirement_state",
                        str(error) or error.__class__.__name__,
                    )
                )
        return sorted(records, key=lambda item: (item.created_at, item.resolution_id)), issues

    def _root(self, task_id: str) -> Path:
        self._validate(task_id)
        return (self.project.tasks_dir / task_id / "requirements").resolve()

    def _path(self, task_id: str, resolution_id: str) -> Path:
        self._validate(resolution_id)
        root = self._root(task_id)
        path = (root / f"{resolution_id}.json").resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise ProjectBoundaryError("Requirement path escapes task") from error
        return path

    @staticmethod
    def _validate(value: str) -> None:
        if not SAFE_ID.fullmatch(value):
            raise ProjectBoundaryError(f"Invalid requirement identity: {value!r}")

    def _validate_record(self, record: ResolvedTaskRequirements) -> None:
        if record.project != self.project.project_name:
            raise ValueError("Requirement project identity mismatch")
        if record.outer_attempt < 1:
            raise ValueError("Persisted requirement outer_attempt must be positive")
        if record.composition_version != 1:
            raise ValueError("Unsupported requirement composition version")
        if not record.required_capabilities:
            raise ValueError("Resolved required capabilities must not be empty")
        if record.policy_fingerprint is not None and not re.fullmatch(
            r"sha256:[a-f0-9]{64}", record.policy_fingerprint
        ):
            raise ValueError("Requirement policy fingerprint is invalid")
