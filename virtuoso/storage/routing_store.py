"""Append-only project-local routing decision history."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple

from virtuoso.core.routing import RoutingDecision

from .filesystem import atomic_create_json
from .project_store import ProjectBoundaryError, ProjectStore


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


@dataclass(frozen=True)
class RoutingIssue:
    project: str
    path: Path
    record_type: str
    error: str


class RoutingStore:
    def __init__(self, project: ProjectStore) -> None:
        self.project = project

    def create(self, decision: RoutingDecision) -> RoutingDecision:
        path = self._path(decision.task_id, decision.routing_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not atomic_create_json(path, decision.to_dict()):
            raise FileExistsError(decision.routing_id)
        return decision

    def get(self, task_id: str, routing_id: str) -> RoutingDecision:
        path = self._path(task_id, routing_id)
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        decision = RoutingDecision.from_dict(payload)
        if decision.schema_version != 1:
            raise ValueError(f"Unsupported routing schema: {decision.schema_version}")
        if decision.task_id != task_id or decision.routing_id != routing_id:
            raise ValueError(f"Routing identity mismatch: {path}")
        return decision

    def scan(self, task_id: str) -> Tuple[List[RoutingDecision], List[RoutingIssue]]:
        root = self._root(task_id)
        if not root.is_dir():
            return [], []
        records, issues = [], []
        for path in sorted(root.glob("routing_*.json")):
            try:
                records.append(self.get(task_id, path.stem))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append(RoutingIssue(self.project.project_name, path, "routing_state", str(error)))
        return sorted(
            records, key=lambda item: (item.created_at, item.routing_id)
        ), issues

    def _root(self, task_id: str) -> Path:
        self._validate(task_id)
        return (self.project.tasks_dir / task_id / "routing").resolve()

    def _path(self, task_id: str, routing_id: str) -> Path:
        self._validate(routing_id)
        root = self._root(task_id)
        path = (root / f"{routing_id}.json").resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise ProjectBoundaryError("Routing path escapes task") from error
        return path

    @staticmethod
    def _validate(value: str) -> None:
        if not SAFE_ID.fullmatch(value):
            raise ProjectBoundaryError(f"Invalid routing identity: {value!r}")
