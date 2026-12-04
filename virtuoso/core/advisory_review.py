"""Snapshot-bound advisory reviewer contracts and strict finding validation."""

import hashlib
import json
import re
import uuid
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import PurePosixPath
from typing import Optional, Tuple


DEFAULT_MAX_FINDINGS = 50
DEFAULT_MAX_SUMMARY_CHARS = 2000
DEFAULT_MAX_FINDING_CHARS = 2000
DEFAULT_MAX_PATCH_BYTES = 256 * 1024


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class AdvisoryReviewStatus(str, Enum):
    GENERATED = "generated"
    FAILED = "failed"


class AdvisoryVerdict(str, Enum):
    LOOKS_GOOD = "looks_good"
    NEEDS_CHANGES = "needs_changes"
    HIGH_RISK = "high_risk"
    UNCERTAIN = "uncertain"


class FindingSeverity(str, Enum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class FindingCategory(str, Enum):
    CORRECTNESS = "correctness"
    SECURITY = "security"
    RELIABILITY = "reliability"
    TESTING = "testing"
    MAINTAINABILITY = "maintainability"
    PERFORMANCE = "performance"
    DOCUMENTATION = "documentation"
    ARCHITECTURE = "architecture"
    OTHER = "other"


def _record_fields(payload: object, label: str) -> dict:
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must be a JSON object")
    return dict(payload)


def _required(values: dict, name: str) -> object:
    if name not in values:
        raise ValueError(f"Missing required field: {name}")
    return values[name]


@dataclass(frozen=True)
class ReviewFinding:
    finding_id: str
    severity: FindingSeverity
    category: FindingCategory
    file: Optional[str]
    line_start: Optional[int]
    line_end: Optional[int]
    title: str
    message: str
    suggested_action: str

    def to_dict(self) -> dict:
        payload = asdict(self)
        payload["severity"] = self.severity.value
        payload["category"] = self.category.value
        return payload

    @classmethod
    def from_dict(cls, payload: dict) -> "ReviewFinding":
        values = _record_fields(payload, "Advisory review finding")
        values["severity"] = FindingSeverity(_required(values, "severity"))
        values["category"] = FindingCategory(_required(values, "category"))
        return cls(**values)


@dataclass(frozen=True)
class AdvisoryReviewContext:
    task_id: str
    project: str
    workspace_id: str
    snapshot_commit: str
    base_revision: str
    implementing_agent: str
    task_description: str
    patch: str
    changed_files: Tuple[str, ...]
    validation: dict
    conventions: str
    source_fingerprint: str


@dataclass(frozen=True)
class ReviewSuggestion:
    schema_version: int
    suggestion_id: str
    task_id: str
    project: str
    workspace_id: str
    snapshot_commit: str
    reviewer: str
    reviewer_version: str
    status: AdvisoryReviewStatus
    verdict: AdvisoryVerdict
    confidence: float
    summary: str
    findings: Tuple[ReviewFinding, ...]
    created_at: str
    source_fingerprint: str
    event_id: str
    failure_reason: Optional[str] = None
    reviewer_context_version: int = 1
    reviewer_selection_id: Optional[str] = None
    reviewer_selection_mode: Optional[str] = None
    reviewer_selection_reason: Optional[str] = None
    reviewer_policy_fingerprint: Optional[str] = None

    def to_dict(self) -> dict:
        payload = asdict(self)
        payload["status"] = self.status.value
        payload["verdict"] = self.verdict.value
        payload["findings"] = [item.to_dict() for item in self.findings]
        return payload

    @classmethod
    def from_dict(cls, payload: dict) -> "ReviewSuggestion":
        values = _record_fields(payload, "Advisory review suggestion")
        values["status"] = AdvisoryReviewStatus(_required(values, "status"))
        values["verdict"] = AdvisoryVerdict(_required(values, "verdict"))
        values["findings"] = tuple(
            ReviewFinding.from_dict(item) for item in values.get("findings", ())
        )
        values.setdefault("reviewer_context_version", 1)
        values.setdefault("reviewer_selection_id", None)
        values.setdefault("reviewer_selection_mode", None)
        values.setdefault("reviewer_selection_reason", None)
        values.setdefault("reviewer_policy_fingerprint", None)
        return cls(**values)

    @classmethod
    def failed(
        cls,
        context: AdvisoryReviewContext,
        *,
        reviewer: str,
        reviewer_version: str,
        reason: str,
        reviewer_selection_id: Optional[str] = None,
        reviewer_selection_mode: Optional[str] = None,
        reviewer_selection_reason: Optional[str] = None,
        reviewer_policy_fingerprint: Optional[str] = None,
    ) -> "ReviewSuggestion":
        return cls(
            1,
            f"review_suggestion_{uuid.uuid4().hex}",
            context.task_id,
            context.project,
            context.workspace_id,
            context.snapshot_commit,
            reviewer,
            reviewer_version,
            AdvisoryReviewStatus.FAILED,
            AdvisoryVerdict.UNCERTAIN,
            0.0,
            "Advisory review failed",
            (),
            utc_now(),
            context.source_fingerprint,
            f"event_{uuid.uuid4().hex}",
            _bounded(reason, 500),
            1,
            reviewer_selection_id,
            reviewer_selection_mode,
            reviewer_selection_reason,
            reviewer_policy_fingerprint,
        )


class AdvisoryReviewResultError(ValueError):
    pass


class AdvisoryReviewExecutionError(RuntimeError):
    pass


class AdvisoryReviewer(ABC):
    name: str
    version: str

    @abstractmethod
    def review(self, context: AdvisoryReviewContext) -> ReviewSuggestion:
        raise NotImplementedError


def parse_review_suggestion(
    output: str,
    context: AdvisoryReviewContext,
    *,
    reviewer: str,
    reviewer_version: str,
    max_findings: int = DEFAULT_MAX_FINDINGS,
    max_summary_chars: int = DEFAULT_MAX_SUMMARY_CHARS,
    max_finding_chars: int = DEFAULT_MAX_FINDING_CHARS,
) -> ReviewSuggestion:
    try:
        payload = json.loads(output)
    except (TypeError, json.JSONDecodeError) as error:
        raise AdvisoryReviewResultError("Reviewer output is not valid JSON") from error
    if not isinstance(payload, dict):
        raise AdvisoryReviewResultError("Reviewer output must be a JSON object")
    allowed = {"schema_version", "verdict", "confidence", "summary", "findings"}
    if set(payload) - allowed:
        raise AdvisoryReviewResultError("Reviewer output contains unknown fields")
    if payload.get("schema_version") != 1:
        raise AdvisoryReviewResultError("Reviewer schema_version must be 1")
    try:
        verdict = AdvisoryVerdict(payload.get("verdict"))
    except ValueError as error:
        raise AdvisoryReviewResultError("Reviewer verdict is invalid") from error
    confidence = payload.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise AdvisoryReviewResultError("Reviewer confidence must be a number")
    confidence = float(confidence)
    if not 0 <= confidence <= 1:
        raise AdvisoryReviewResultError("Reviewer confidence must be between 0 and 1")
    summary = _text(payload.get("summary"), "summary", max_summary_chars)
    raw_findings = payload.get("findings")
    if not isinstance(raw_findings, list) or len(raw_findings) > max_findings:
        raise AdvisoryReviewResultError("Reviewer findings exceed the configured limit")
    findings, identifiers = [], set()
    fields = {
        "finding_id", "severity", "category", "file", "line_start", "line_end",
        "title", "message", "suggested_action",
    }
    for raw in raw_findings:
        if not isinstance(raw, dict) or set(raw) != fields:
            raise AdvisoryReviewResultError("Review finding fields are invalid")
        finding_id = raw["finding_id"]
        if not isinstance(finding_id, str) or not re.fullmatch(r"finding_[A-Za-z0-9_.-]{1,64}", finding_id):
            raise AdvisoryReviewResultError("Review finding id is invalid")
        if finding_id in identifiers:
            raise AdvisoryReviewResultError("Review finding ids must be unique")
        identifiers.add(finding_id)
        try:
            severity = FindingSeverity(raw["severity"])
            category = FindingCategory(raw["category"])
        except ValueError as error:
            raise AdvisoryReviewResultError("Review finding taxonomy is invalid") from error
        file = _safe_file(raw["file"])
        start, end = raw["line_start"], raw["line_end"]
        if (start is None) != (end is None):
            raise AdvisoryReviewResultError("Finding line range must be complete")
        if start is not None and (
            isinstance(start, bool) or isinstance(end, bool)
            or not isinstance(start, int) or not isinstance(end, int)
            or start < 1 or end < start
        ):
            raise AdvisoryReviewResultError("Finding line range is invalid")
        findings.append(
            ReviewFinding(
                finding_id, severity, category, file, start, end,
                _text(raw["title"], "finding title", 300),
                _text(raw["message"], "finding message", max_finding_chars),
                _text(raw["suggested_action"], "suggested action", max_finding_chars),
            )
        )
    return ReviewSuggestion(
        1,
        f"review_suggestion_{uuid.uuid4().hex}",
        context.task_id,
        context.project,
        context.workspace_id,
        context.snapshot_commit,
        reviewer,
        reviewer_version,
        AdvisoryReviewStatus.GENERATED,
        verdict,
        confidence,
        summary,
        tuple(findings),
        utc_now(),
        context.source_fingerprint,
        f"event_{uuid.uuid4().hex}",
    )


def review_context_fingerprint(
    *, snapshot_commit: str, base_revision: str, validation_id: str,
    task_fingerprint: str, conventions: str,
) -> str:
    payload = {
        "snapshot_commit": snapshot_commit,
        "base_revision": base_revision,
        "validation_id": validation_id,
        "task_fingerprint": task_fingerprint,
        "conventions_sha256": hashlib.sha256(conventions.encode()).hexdigest(),
        "reviewer_context_version": 1,
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _safe_file(value) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not value or "\\" in value:
        raise AdvisoryReviewResultError("Finding file path is invalid")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or "." in path.parts:
        raise AdvisoryReviewResultError("Finding file path is unsafe")
    return path.as_posix()


def _text(value, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise AdvisoryReviewResultError(f"Reviewer {field} is invalid")
    return value.strip()


def _bounded(value: str, limit: int) -> str:
    return (" ".join(str(value).split())[:limit] or "advisory_review_failed")
