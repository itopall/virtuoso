"""Strict project-local policy for deterministic advisory-reviewer routing."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple

from virtuoso.reviewers.registry import ReviewerRegistry
from .project_store import ProjectStore


class ReviewerRoutingPolicyError(ValueError):
    pass


@dataclass(frozen=True)
class ReviewerRoutingPolicy:
    schema_version: int = 1
    preferred_reviewers: Tuple[str, ...] = ()
    excluded_reviewers: Tuple[str, ...] = ()
    fingerprint: str | None = None

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "preferred_reviewers": list(self.preferred_reviewers),
            "excluded_reviewers": list(self.excluded_reviewers),
            "fingerprint": self.fingerprint,
        }


class ReviewerRoutingPolicyLoader:
    def __init__(self, project: ProjectStore, registry: ReviewerRegistry) -> None:
        self.project = project
        self.registry = registry

    @property
    def path(self) -> Path:
        canonical = self.project.project_ai_dir / "review-routing.json"
        compatibility = self.project.state_dir / "review-routing.json"
        return canonical if canonical.exists() or not compatibility.exists() else compatibility

    def load(self) -> ReviewerRoutingPolicy:
        if not self.path.exists():
            return ReviewerRoutingPolicy()
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ReviewerRoutingPolicyError(
                f"Invalid reviewer routing policy: {error}"
            ) from error
        allowed = {"schema_version", "preferred_reviewers", "excluded_reviewers"}
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            raise ReviewerRoutingPolicyError(
                "Reviewer routing policy schema_version must be 1"
            )
        if set(payload) - allowed:
            raise ReviewerRoutingPolicyError(
                "Reviewer routing policy contains unknown fields"
            )
        preferred = self._reviewers(payload.get("preferred_reviewers", ()), "preferred")
        excluded = self._reviewers(payload.get("excluded_reviewers", ()), "excluded")
        overlap = set(preferred) & set(excluded)
        if overlap:
            raise ReviewerRoutingPolicyError(
                "Reviewers cannot be preferred and excluded: "
                + ", ".join(sorted(overlap))
            )
        normalized = {
            "schema_version": 1,
            "preferred_reviewers": list(preferred),
            "excluded_reviewers": list(excluded),
        }
        fingerprint = "sha256:" + hashlib.sha256(
            json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return ReviewerRoutingPolicy(1, preferred, excluded, fingerprint)

    def _reviewers(self, value, field: str) -> Tuple[str, ...]:
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ReviewerRoutingPolicyError(f"{field} reviewers must be a string list")
        if len(value) != len(set(value)):
            raise ReviewerRoutingPolicyError(f"{field} reviewers contain duplicates")
        known = set(self.registry.keys(enabled_only=False))
        for item in value:
            if item == "auto" or item not in known:
                raise ReviewerRoutingPolicyError(f"Unknown reviewer: {item}")
        return tuple(value)
