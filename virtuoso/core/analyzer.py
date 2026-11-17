"""Advisory task-requirement analysis contracts and strict output validation."""

import hashlib
import json
import uuid
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Iterable, Optional, Tuple, cast

from virtuoso.agents.capabilities import AgentTaskCapability, parse_agent_capabilities


MAX_ANALYZER_OUTPUT_BYTES = 16 * 1024
MAX_REASON_CHARS = 2000
MAX_FAILURE_CHARS = 500


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SuggestionStatus(str, Enum):
    GENERATED = "generated"
    ACCEPTED = "accepted"
    MODIFIED = "modified"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"
    FAILED = "failed"


class TaskKind(str, Enum):
    BUG_FIX = "bug_fix"
    FEATURE = "feature"
    REFACTOR = "refactor"
    TESTING = "testing"
    DOCUMENTATION = "documentation"
    ARCHITECTURE = "architecture"
    INVESTIGATION = "investigation"
    MAINTENANCE = "maintenance"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AnalyzerContext:
    task_id: str
    project: str
    task_text: str
    project_policy: dict
    known_capabilities: Tuple[AgentTaskCapability, ...]
    source_task_fingerprint: str


@dataclass(frozen=True)
class RequirementSuggestion:
    schema_version: int
    suggestion_id: str
    task_id: str
    project: str
    analyzer: str
    analyzer_version: str
    status: SuggestionStatus
    suggested_required_capabilities: Tuple[AgentTaskCapability, ...]
    suggested_preferred_capabilities: Tuple[AgentTaskCapability, ...]
    suggested_task_kind: TaskKind
    confidence: float
    reason: str
    created_at: str
    source_task_fingerprint: str
    failure_reason: Optional[str] = None
    event_id: Optional[str] = None

    def to_dict(self) -> dict:
        payload = asdict(self)
        payload["status"] = self.status.value
        payload["suggested_task_kind"] = self.suggested_task_kind.value
        payload["suggested_required_capabilities"] = [
            item.value for item in self.suggested_required_capabilities
        ]
        payload["suggested_preferred_capabilities"] = [
            item.value for item in self.suggested_preferred_capabilities
        ]
        return payload

    @classmethod
    def from_dict(cls, payload: dict) -> "RequirementSuggestion":
        values = dict(payload)
        values["status"] = SuggestionStatus(values["status"])
        values["suggested_task_kind"] = TaskKind(values["suggested_task_kind"])
        values["suggested_required_capabilities"] = tuple(
            AgentTaskCapability(item)
            for item in values.get("suggested_required_capabilities", ())
        )
        values["suggested_preferred_capabilities"] = tuple(
            AgentTaskCapability(item)
            for item in values.get("suggested_preferred_capabilities", ())
        )
        return cls(**values)

    @classmethod
    def failed(
        cls,
        context: AnalyzerContext,
        *,
        analyzer: str,
        analyzer_version: str,
        reason: str,
    ) -> "RequirementSuggestion":
        suggestion_id = f"suggestion_{uuid.uuid4().hex}"
        return cls(
            schema_version=1,
            suggestion_id=suggestion_id,
            task_id=context.task_id,
            project=context.project,
            analyzer=analyzer,
            analyzer_version=analyzer_version,
            status=SuggestionStatus.FAILED,
            suggested_required_capabilities=(),
            suggested_preferred_capabilities=(),
            suggested_task_kind=TaskKind.UNKNOWN,
            confidence=0.0,
            reason="Analysis failed",
            failure_reason=_bounded(reason, MAX_FAILURE_CHARS),
            created_at=utc_now(),
            source_task_fingerprint=context.source_task_fingerprint,
            event_id=f"event_{uuid.uuid4().hex}",
        )


@dataclass(frozen=True)
class RequirementSuggestionDecision:
    schema_version: int
    decision_id: str
    suggestion_id: str
    task_id: str
    project: str
    status: SuggestionStatus
    required_capabilities: Tuple[AgentTaskCapability, ...]
    preferred_capabilities: Tuple[AgentTaskCapability, ...]
    decided_by: str
    decided_at: str
    reason: str = ""
    event_id: Optional[str] = None

    def to_dict(self) -> dict:
        payload = asdict(self)
        payload["status"] = self.status.value
        payload["required_capabilities"] = [item.value for item in self.required_capabilities]
        payload["preferred_capabilities"] = [item.value for item in self.preferred_capabilities]
        return payload

    @classmethod
    def from_dict(cls, payload: dict) -> "RequirementSuggestionDecision":
        values = dict(payload)
        values["status"] = SuggestionStatus(values["status"])
        values["required_capabilities"] = tuple(
            AgentTaskCapability(item) for item in values.get("required_capabilities", ())
        )
        values["preferred_capabilities"] = tuple(
            AgentTaskCapability(item) for item in values.get("preferred_capabilities", ())
        )
        return cls(**values)


class AnalyzerResultError(ValueError):
    pass


class AnalyzerExecutionError(RuntimeError):
    pass


class TaskRequirementAnalyzer(ABC):
    name: str
    version: str

    @abstractmethod
    def analyze(self, context: AnalyzerContext) -> RequirementSuggestion:
        raise NotImplementedError


def parse_structured_suggestion(
    output: str,
    context: AnalyzerContext,
    *,
    analyzer: str,
    analyzer_version: str,
) -> RequirementSuggestion:
    if not isinstance(output, str) or len(output.encode("utf-8")) > MAX_ANALYZER_OUTPUT_BYTES:
        raise AnalyzerResultError("Analyzer output is empty or exceeds the size limit")
    try:
        payload = json.loads(output)
    except json.JSONDecodeError as error:
        raise AnalyzerResultError("Analyzer output is not valid JSON") from error
    if not isinstance(payload, dict):
        raise AnalyzerResultError("Analyzer output must be a JSON object")
    allowed = {
        "schema_version",
        "required_capabilities",
        "preferred_capabilities",
        "task_kind",
        "confidence",
        "reason",
    }
    unknown = set(payload) - allowed
    if unknown:
        raise AnalyzerResultError(
            "Analyzer output has unknown fields: " + ", ".join(sorted(unknown))
        )
    if payload.get("schema_version") != 1:
        raise AnalyzerResultError("Analyzer output schema_version must be 1")
    # A missing or non-iterable field raises TypeError inside
    # parse_agent_capabilities, which is turned into AnalyzerResultError below.
    try:
        required = parse_agent_capabilities(
            cast(Iterable[str], payload.get("required_capabilities")),
            field_name="analyzer required_capabilities",
            allow_empty=True,
        )
        preferred = parse_agent_capabilities(
            cast(Iterable[str], payload.get("preferred_capabilities")),
            field_name="analyzer preferred_capabilities",
            allow_empty=True,
        )
        task_kind = TaskKind(payload.get("task_kind"))
    except (TypeError, ValueError) as error:
        raise AnalyzerResultError(str(error)) from error
    overlap = set(required).intersection(preferred)
    if overlap:
        raise AnalyzerResultError("A capability cannot be both required and preferred")
    confidence = payload.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise AnalyzerResultError("Analyzer confidence must be a number")
    confidence = float(confidence)
    if not 0.0 <= confidence <= 1.0:
        raise AnalyzerResultError("Analyzer confidence must be between 0 and 1")
    reason = payload.get("reason")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > MAX_REASON_CHARS:
        raise AnalyzerResultError("Analyzer reason must contain 1 to 2000 characters")
    return RequirementSuggestion(
        schema_version=1,
        suggestion_id=f"suggestion_{uuid.uuid4().hex}",
        task_id=context.task_id,
        project=context.project,
        analyzer=analyzer,
        analyzer_version=analyzer_version,
        status=SuggestionStatus.GENERATED,
        suggested_required_capabilities=required,
        suggested_preferred_capabilities=preferred,
        suggested_task_kind=task_kind,
        confidence=confidence,
        reason=reason.strip(),
        created_at=utc_now(),
        source_task_fingerprint=context.source_task_fingerprint,
        event_id=f"event_{uuid.uuid4().hex}",
    )


def task_source_fingerprint(task_text: str, state) -> str:
    payload = {
        "task_text": task_text,
        "requested_agent": state.requested_agent,
        "required_capabilities": list(state.required_capabilities),
        "preferred_capabilities": list(state.preferred_capabilities),
        "excluded_agents": list(state.excluded_agents),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _bounded(value: str, limit: int) -> str:
    normalized = " ".join(str(value).split())
    return normalized[:limit] or "analyzer_failed"
