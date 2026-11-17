"""Typed, read-oriented observability and replay contracts."""

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Optional, Tuple


class SpanKind(str, Enum):
    PLANNING = "planning"
    REQUIREMENT_RESOLUTION = "requirement_resolution"
    ROUTING = "routing"
    WORKSPACE = "workspace"
    EXECUTION = "execution"
    VALIDATION = "validation"
    ADVISORY_REVIEW = "advisory_review"
    HUMAN_REVIEW = "human_review"
    ARTIFACT = "artifact"
    DELEGATION = "delegation"
    CONTINUATION = "continuation"
    INTEGRATION = "integration"
    PUBLISH = "publish"


class SystemHealthStatus(str, Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    OPERATOR_ATTENTION = "operator_attention"


@dataclass(frozen=True)
class HealthCheck:
    name: str
    status: str
    summary: str
    details: dict

    def __post_init__(self) -> None:
        if self.status not in {"pass", "warning", "attention"}:
            raise ValueError("health_check_status_invalid")

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class SystemHealthReport:
    schema_version: int
    status: SystemHealthStatus
    generated_at: str
    checks: Tuple[HealthCheck, ...]
    warning_count: int
    attention_count: int

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ValueError("system_health_schema_invalid")

    def to_dict(self) -> dict:
        value = asdict(self)
        value["status"] = self.status.value
        value["checks"] = [item.to_dict() for item in self.checks]
        return value


@dataclass(frozen=True)
class SupportBundle:
    schema_version: int
    generated_at: str
    generated_by: str
    sanitized_config: dict
    health: dict
    architecture_versions: dict
    issue_summaries: Tuple[dict, ...]
    journal_summaries: Tuple[dict, ...]
    recent_events: Tuple[dict, ...]
    truncation: dict
    content_fingerprint: str

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ValueError("support_bundle_schema_invalid")
        if not self.content_fingerprint.startswith("sha256:"):
            raise ValueError("support_bundle_fingerprint_invalid")

    def to_dict(self) -> dict:
        value = asdict(self)
        for name in ("issue_summaries", "journal_summaries", "recent_events"):
            value[name] = list(value[name])
        return value


@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    goal_id: Optional[str]
    plan_version_id: Optional[str]
    task_id: Optional[str]
    attempt: Optional[int]
    run_id: Optional[str]

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ExecutionSpan:
    span_id: str
    trace_id: str
    parent_span_id: Optional[str]
    kind: SpanKind
    name: str
    started_at: Optional[str]
    finished_at: Optional[str]
    status: str
    subject_id: str
    metadata: dict

    def to_dict(self) -> dict:
        value = asdict(self)
        value["kind"] = self.kind.value
        return value


@dataclass(frozen=True)
class TimelineItem:
    timestamp: Optional[str]
    kind: str
    title: str
    subject: str
    actor: Optional[str]
    status: str
    reason: Optional[str]
    record_reference: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class UsageRecord:
    schema_version: int
    usage_id: str
    subject_type: str
    subject_id: str
    agent_or_reviewer: Optional[str]
    operation_kind: str
    status: str
    started_at: Optional[str]
    duration_ms: Optional[int]
    exit_code: Optional[int]
    stdout_bytes: Optional[int]
    stderr_bytes: Optional[int]
    input_context_bytes: Optional[int]
    output_bytes: Optional[int]
    provider_reported_usage: Optional[dict]
    estimated_cost: Optional[str]
    currency: Optional[str]
    source: str
    accuracy: dict
    trace_id: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class UsageCostRates:
    cost_per_input_token: Optional[str] = None
    cost_per_output_token: Optional[str] = None
    currency: str = "USD"

    def __post_init__(self):
        if not isinstance(self.currency, str) or len(self.currency) != 3 or not self.currency.isupper():
            raise ValueError("Usage currency must be a three-letter uppercase code")
        for value in (self.cost_per_input_token, self.cost_per_output_token):
            if value is None:
                continue
            try:
                parsed = Decimal(value)
            except InvalidOperation as error:
                raise ValueError("Usage cost rate must be decimal") from error
            if parsed < 0:
                raise ValueError("Usage cost rate cannot be negative")

    @property
    def configured(self) -> bool:
        return self.cost_per_input_token is not None and self.cost_per_output_token is not None

    def estimate(self, provider_usage: Optional[dict]) -> Optional[str]:
        if not self.configured or provider_usage is None:
            return None
        value = (
            Decimal(self.cost_per_input_token) * provider_usage["input_tokens"]  # pyright: ignore[reportArgumentType]  # baseline: see quality report
            + Decimal(self.cost_per_output_token) * provider_usage["output_tokens"]  # pyright: ignore[reportArgumentType]  # baseline: see quality report
        )
        return format(value.normalize(), "f")


@dataclass(frozen=True)
class ExecutionReplayBundle:
    schema_version: int
    trace: dict
    task: dict
    requirements: Optional[dict]
    routing: Optional[dict]
    selected_agent: Optional[str]
    execution_context: Optional[dict]
    policy_id: Optional[str]
    policy_version: Optional[int]
    policy_fingerprint: Optional[str]
    dependency_snapshot_ids: Tuple[str, ...]
    artifact_handoffs: Tuple[dict, ...]
    workspace: Optional[dict]
    validations: Tuple[dict, ...]
    reviewer_routing: Tuple[dict, ...]
    advisory_reviews: Tuple[dict, ...]
    human_reviews: Tuple[dict, ...]
    run_result: Optional[dict]
    usage: Optional[dict]
    record_references: dict
    issues: Tuple[str, ...]
    content_fingerprint: str

    def to_dict(self) -> dict:
        value = asdict(self)
        for name in (
            "dependency_snapshot_ids", "artifact_handoffs", "validations",
            "reviewer_routing", "advisory_reviews", "human_reviews", "issues",
        ):
            value[name] = list(value[name])
        return value


@dataclass(frozen=True)
class PlanReplayBundle:
    schema_version: int
    goal: dict
    plan_version: dict
    policy: dict
    node_task_links: Tuple[dict, ...]
    accepted_snapshots: Tuple[dict, ...]
    integrations: Tuple[dict, ...]
    local_publishes: Tuple[dict, ...]
    remote_delivery_ids: Tuple[str, ...]
    pull_request_record_ids: Tuple[str, ...]
    issues: Tuple[str, ...]
    content_fingerprint: str

    def to_dict(self):
        value=asdict(self)
        for name in ("node_task_links","accepted_snapshots","integrations","local_publishes","remote_delivery_ids","pull_request_record_ids","issues"):
            value[name]=list(value[name])
        return value


def canonical_fingerprint(value: Any) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def stable_id(prefix: str, value: Any, length: int = 32) -> str:
    return prefix + canonical_fingerprint(value)[7:7 + length]


def duration_ms(started_at: Optional[str], finished_at: Optional[str]) -> Optional[int]:
    if not started_at or not finished_at:
        return None
    try:
        started = datetime.fromisoformat(started_at)
        finished = datetime.fromisoformat(finished_at)
    except (TypeError, ValueError):
        return None
    value = int((finished - started).total_seconds() * 1000)
    return value if value >= 0 else None


def validate_provider_usage(value: Any) -> Optional[dict]:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"input_tokens", "output_tokens"}:
        return None
    if any(isinstance(item, bool) or not isinstance(item, int) or item < 0 for item in value.values()):
        return None
    return {
        "input_tokens": value["input_tokens"],
        "output_tokens": value["output_tokens"],
        "total_tokens": value["input_tokens"] + value["output_tokens"],
    }


def paginate(items, *, cursor: Optional[str] = None, limit: int = 50, max_limit: int = 100) -> dict:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= max_limit:
        raise ValueError(f"Pagination limit must be between 1 and {max_limit}")
    offset = 0
    if cursor:
        if not isinstance(cursor, str) or not cursor.startswith("offset:"):
            raise ValueError("Pagination cursor is invalid")
        try:
            offset = int(cursor.split(":", 1)[1])
        except ValueError as error:
            raise ValueError("Pagination cursor is invalid") from error
        if offset < 0 or offset > len(items):
            raise ValueError("Pagination cursor is out of bounds")
    selected = list(items[offset:offset + limit])
    next_offset = offset + len(selected)
    return {
        "items": [item.to_dict() if hasattr(item, "to_dict") else item for item in selected],
        "next_cursor": f"offset:{next_offset}" if next_offset < len(items) else None,
        "total": len(items),
        "limit": limit,
    }
