"""Reviewer boundary; operator decisions are the default implementation."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional

from .models import ReviewRecord


@dataclass(frozen=True)
class ReviewContext:
    task_id: str
    workspace_id: str
    branch: str
    base_revision: str
    validation_summary: str
    changed_files: tuple[str, ...]


class Reviewer(ABC):
    @abstractmethod
    def review(self, context: ReviewContext) -> ReviewRecord:
        """Future automated reviewers implement this boundary."""
        raise NotImplementedError


@dataclass(frozen=True)
class OperatorDecision:
    decision: str
    reviewer: str
    reason: Optional[str] = None
