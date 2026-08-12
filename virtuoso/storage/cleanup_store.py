"""Append-preserving cleanup plan history."""

import json
import re
from pathlib import Path
from typing import List, Tuple

from virtuoso.core.models import CleanupPlan, CleanupPlanStatus

from .filesystem import atomic_create_json, atomic_write_json
from .locking import FileLock
from .project_store import ProjectBoundaryError, ProjectStore


PLAN_ID = re.compile(r"^cleanup_[a-f0-9]{32}$")
TRANSITIONS = {
    CleanupPlanStatus.DRAFT: {CleanupPlanStatus.READY, CleanupPlanStatus.CANCELLED},
    CleanupPlanStatus.READY: {CleanupPlanStatus.AUTHORIZED, CleanupPlanStatus.CANCELLED},
    CleanupPlanStatus.AUTHORIZED: {CleanupPlanStatus.EXECUTED, CleanupPlanStatus.FAILED},
    CleanupPlanStatus.EXECUTED: set(),
    CleanupPlanStatus.FAILED: set(),
    CleanupPlanStatus.CANCELLED: set(),
}


class InvalidCleanupTransition(ValueError):
    pass


class CleanupStore:
    def __init__(self, project: ProjectStore) -> None:
        self.project = project
        self.root = project.ai_dir / "cleanup" / "plans"

    def create(self, plan: CleanupPlan) -> CleanupPlan:
        path = self._path(plan.plan_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not atomic_create_json(path, plan.to_dict()):
            raise FileExistsError(plan.plan_id)
        return plan

    def get(self, plan_id: str) -> CleanupPlan:
        path = self._path(plan_id)
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ValueError("Cleanup plan must be an object")
        plan = CleanupPlan.from_dict(payload)
        if plan.schema_version != 1 or plan.plan_id != plan_id:
            raise ValueError("Cleanup plan identity/schema mismatch")
        if plan.project != self.project.project_name:
            raise ValueError("Cleanup plan project mismatch")
        return plan

    def update(self, plan: CleanupPlan) -> CleanupPlan:
        with FileLock(
            self.project.ai_dir / "locks" / f"cleanup-write-{plan.plan_id}.lock",
            owner=f"cleanup:write:{plan.plan_id}",
            timeout_seconds=5,
            stale_after_seconds=300,
        ):
            current = self.get(plan.plan_id)
            current_actions = [
                (item.action_id, item.action_type, item.resource_id, item.path, item.expected)
                for item in current.actions
            ]
            next_actions = [
                (item.action_id, item.action_type, item.resource_id, item.path, item.expected)
                for item in plan.actions
            ]
            if current_actions != next_actions or current.created_by != plan.created_by:
                raise InvalidCleanupTransition("Cleanup plan actions are immutable")
            if plan.status != current.status and plan.status not in TRANSITIONS[current.status]:
                raise InvalidCleanupTransition(
                    f"Cannot transition cleanup from {current.status.value} to {plan.status.value}"
                )
            atomic_write_json(self._path(plan.plan_id), plan.to_dict())
        return plan

    def scan(self) -> Tuple[List[CleanupPlan], list]:
        records, issues = [], []
        if not self.root.is_dir():
            return records, issues
        for path in sorted(self.root.glob("cleanup_*.json")):
            try:
                records.append(self.get(path.stem))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append((path, str(error) or error.__class__.__name__))
        return records, issues

    def operation_lock(self, plan_id: str) -> FileLock:
        self._validate(plan_id)
        return FileLock(
            self.project.ai_dir / "locks" / f"cleanup-{plan_id}.lock",
            owner=f"cleanup:{plan_id}",
            timeout_seconds=30,
            stale_after_seconds=300,
        )

    def _path(self, plan_id: str) -> Path:
        self._validate(plan_id)
        path = (self.root / f"{plan_id}.json").resolve()
        try:
            path.relative_to(self.root.resolve())
        except ValueError as error:
            raise ProjectBoundaryError("Cleanup plan path escapes root") from error
        return path

    @staticmethod
    def _validate(plan_id: str) -> None:
        if not PLAN_ID.fullmatch(plan_id):
            raise ProjectBoundaryError(f"Invalid cleanup plan id: {plan_id!r}")
