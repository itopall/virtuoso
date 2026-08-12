"""Durable workspace-specific validation history."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple

from virtuoso.core.models import ValidationResult

from .filesystem import atomic_create_json, atomic_write_json
from .locking import FileLock
from .project_store import ProjectBoundaryError, ProjectStore


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


@dataclass(frozen=True)
class ValidationIssue:
    project: str
    path: Path
    record_type: str
    error: str


class ValidationStore:
    def __init__(self, project: ProjectStore) -> None:
        self.project = project

    def create(self, record: ValidationResult) -> ValidationResult:
        path = self._path(record.task_id, record.validation_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not atomic_create_json(path, record.to_dict()):
            raise FileExistsError(record.validation_id)
        return record

    def get(self, task_id: str, validation_id: str) -> ValidationResult:
        path = self._path(task_id, validation_id)
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ValueError(f"Validation record must be an object: {path}")
        record = ValidationResult.from_dict(payload)
        if record.schema_version != 1:
            raise ValueError(f"Unsupported validation schema: {record.schema_version}")
        if record.task_id != task_id or record.validation_id != validation_id:
            raise ValueError(f"Validation identity mismatch: {path}")
        return record

    def update(self, record: ValidationResult) -> ValidationResult:
        with self._lock(record.validation_id):
            self.get(record.task_id, record.validation_id)
            atomic_write_json(
                self._path(record.task_id, record.validation_id), record.to_dict()
            )
        return record

    def scan(self, task_id: str) -> Tuple[List[ValidationResult], List[ValidationIssue]]:
        root = self._root(task_id)
        records, issues = [], []
        if not root.is_dir():
            return records, issues
        for path in sorted(root.glob("validation_*.json")):
            try:
                records.append(self.get(task_id, path.stem))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append(
                    ValidationIssue(
                        self.project.project_name,
                        path,
                        "validation_state",
                        str(error) or error.__class__.__name__,
                    )
                )
        return records, issues

    def _root(self, task_id: str) -> Path:
        self._validate(task_id)
        return (self.project.tasks_dir / task_id / "validations").resolve()

    def _path(self, task_id: str, validation_id: str) -> Path:
        self._validate(validation_id)
        root = self._root(task_id)
        path = (root / f"{validation_id}.json").resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise ProjectBoundaryError("Validation path escapes task") from error
        return path

    @staticmethod
    def _validate(value: str) -> None:
        if not SAFE_ID.fullmatch(value):
            raise ProjectBoundaryError(f"Invalid validation identity: {value!r}")

    def _lock(self, validation_id: str) -> FileLock:
        return FileLock(
            self.project.ai_dir / "locks" / f"validation-{validation_id}.lock",
            owner="validation:update",
            timeout_seconds=5,
            stale_after_seconds=300,
        )
