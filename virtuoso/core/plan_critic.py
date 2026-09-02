"""Immutable, advisory-only review evidence for schema-v2 plan proposals."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, fields
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple

from virtuoso.core.planning import PlanProposal, canonical_fingerprint, utc_now


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
FINGERPRINT = re.compile(r"^sha256:[0-9a-f]{64}$")
EXECUTABLE_LINE = re.compile(
    r"(?im)^\s*(?:\$\s*)?(?:sudo|sh|bash|zsh|fish|cmd|powershell|pwsh|"
    r"rm|mv|cp|chmod|chown|curl|wget|git|python\d*|pip\d*|npm|yarn|pnpm|"
    r"make|docker|podman|kubectl|systemctl)\b"
)
ALLOWED_SEVERITIES = frozenset({"info", "warning", "high"})
ALLOWED_CATEGORIES = frozenset({
    "architecture", "dependency", "decomposition", "risk", "validation",
    "concurrency", "maintainability",
})
MAX_DEFAULT_OUTPUT_BYTES = 256 * 1024
MAX_DEFAULT_INPUT_BYTES = 2 * 1024 * 1024


class PlanCriticError(ValueError):
    pass


class PlanCriticStatus(str, Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True)
class PlanCriticEdgeReference:
    prerequisite_task_key: str
    dependent_task_key: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class PlanCriticFinding:
    finding_id: str
    severity: str
    category: str
    title: str
    description: str
    affected_epic_keys: Tuple[str, ...]
    affected_task_keys: Tuple[str, ...]
    affected_dependency_edges: Tuple[PlanCriticEdgeReference, ...]
    recommendation: str

    def to_dict(self) -> dict:
        value = asdict(self)
        value["affected_epic_keys"] = list(self.affected_epic_keys)
        value["affected_task_keys"] = list(self.affected_task_keys)
        value["affected_dependency_edges"] = [
            item.to_dict() for item in self.affected_dependency_edges
        ]
        return value

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "PlanCriticFinding":
        expected = {item.name for item in fields(cls)}
        if not isinstance(value, Mapping) or set(value) != expected:
            raise PlanCriticError("critic_finding_record_schema_invalid")
        raw = dict(value)
        if (
            not isinstance(raw["affected_epic_keys"], list)
            or not isinstance(raw["affected_task_keys"], list)
            or not isinstance(raw["affected_dependency_edges"], list)
            or any(
                not isinstance(item, Mapping)
                or set(item) != {
                    "prerequisite_task_key", "dependent_task_key",
                }
                for item in raw["affected_dependency_edges"]
            )
        ):
            raise PlanCriticError("critic_finding_record_references_invalid")
        raw["affected_epic_keys"] = tuple(raw["affected_epic_keys"])
        raw["affected_task_keys"] = tuple(raw["affected_task_keys"])
        raw["affected_dependency_edges"] = tuple(
            PlanCriticEdgeReference(**item)
            for item in raw["affected_dependency_edges"]
        )
        return cls(**raw)


@dataclass(frozen=True)
class PlanCriticResult:
    schema_version: int
    critic_id: str
    goal_id: str
    plan_id: str
    proposal_id: str
    provider_identity: str
    provider_version: str
    status: PlanCriticStatus
    created_at: str
    summary: str
    overall_risk: str
    findings: Tuple[PlanCriticFinding, ...]
    input_fingerprint: str
    failure_reason: Optional[str] = None

    def to_dict(self) -> dict:
        value = asdict(self)
        value["status"] = self.status.value
        value["findings"] = [item.to_dict() for item in self.findings]
        return value

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "PlanCriticResult":
        expected = {item.name for item in fields(cls)}
        if not isinstance(value, Mapping) or set(value) != expected:
            raise PlanCriticError("critic_result_record_schema_invalid")
        raw = dict(value)
        try:
            raw["status"] = PlanCriticStatus(raw["status"])
            raw["findings"] = tuple(
                PlanCriticFinding.from_dict(item) for item in raw["findings"]
            )
            result = cls(**raw)
        except (TypeError, ValueError, KeyError) as error:
            raise PlanCriticError("critic_result_record_invalid") from error
        validate_plan_critic_result(result)
        return result

    @classmethod
    def failed(
        cls,
        context: "PlanCriticContext",
        provider_identity: str,
        provider_version: str,
        reason: object,
    ) -> "PlanCriticResult":
        return cls(
            1, f"critic_{uuid.uuid4().hex}", context.goal_id,
            context.plan_id, context.plan_id, provider_identity,
            provider_version, PlanCriticStatus.FAILED, utc_now(),
            "Plan critic unavailable", "warning", (),
            context.input_fingerprint, _bounded_failure(reason),
        )


@dataclass(frozen=True)
class PlanCriticContext:
    goal_id: str
    plan_id: str
    project: str
    project_path: str
    input_fingerprint: str
    serialized_input: str
    known_task_keys: Tuple[str, ...]
    known_epic_keys: Tuple[str, ...]
    known_dependency_edges: Tuple[Tuple[str, str], ...]

    @classmethod
    def create(
        cls,
        proposal: PlanProposal,
        project_path: Path,
        payload: Mapping[str, Any],
    ) -> "PlanCriticContext":
        serialized = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        )
        try:
            serialized_size = len(serialized.encode("utf-8", errors="strict"))
        except UnicodeEncodeError as error:
            raise PlanCriticError("critic_input_encoding_invalid") from error
        if serialized_size > MAX_DEFAULT_INPUT_BYTES:
            raise PlanCriticError("critic_input_size_exceeded")
        node_keys = {item.node_id: item.node_key for item in proposal.nodes}
        return cls(
            proposal.goal_id, proposal.plan_id, proposal.project,
            str(Path(project_path).resolve()), canonical_fingerprint(payload),
            serialized, tuple(sorted(node_keys.values())),
            tuple(sorted(item.epic_key for item in proposal.epics)),
            tuple(sorted(
                (node_keys[item.from_node], node_keys[item.to_node])
                for item in proposal.edges
            )),
        )


class PlanCritic(ABC):
    """A provider-neutral interface that can only return advisory evidence."""

    @abstractmethod
    def review(self, context: PlanCriticContext) -> PlanCriticResult:
        raise NotImplementedError


def parse_plan_critic_output(
    output: str | bytes,
    context: PlanCriticContext,
    *,
    provider_identity: str,
    provider_version: str,
    max_findings: int = 50,
    max_summary_chars: int = 2000,
    max_finding_chars: int = 2000,
    max_output_bytes: int = MAX_DEFAULT_OUTPUT_BYTES,
) -> PlanCriticResult:
    if isinstance(output, bytes):
        try:
            output = output.decode("utf-8", errors="strict")
        except UnicodeDecodeError as error:
            raise PlanCriticError("critic_output_encoding_invalid") from error
    if not isinstance(output, str):
        raise PlanCriticError("critic_output_must_be_text")
    try:
        output_size = len(output.encode("utf-8", errors="strict"))
    except UnicodeEncodeError as error:
        raise PlanCriticError("critic_output_encoding_invalid") from error
    if output_size > max_output_bytes:
        raise PlanCriticError("critic_output_size_exceeded")
    try:
        raw = json.loads(output, object_pairs_hook=_unique_object)
    except PlanCriticError:
        raise
    except (json.JSONDecodeError, UnicodeError) as error:
        raise PlanCriticError("critic_output_json_invalid") from error
    if (
        not isinstance(raw, dict)
        or set(raw) != {"schema_version", "summary", "overall_risk", "findings"}
        or raw.get("schema_version") != 1
    ):
        raise PlanCriticError("critic_output_schema_invalid")
    if (
        not isinstance(raw["overall_risk"], str)
        or raw["overall_risk"] not in ALLOWED_SEVERITIES
    ):
        raise PlanCriticError("critic_overall_risk_invalid")
    _text(raw["summary"], "summary", max_summary_chars)
    if not isinstance(raw["findings"], list) or len(raw["findings"]) > max_findings:
        raise PlanCriticError("critic_findings_limit_exceeded")
    findings = []
    for index, item in enumerate(raw["findings"]):
        findings.append(_parse_finding(item, index, context, max_finding_chars))
    result = PlanCriticResult(
        1, f"critic_{uuid.uuid4().hex}", context.goal_id,
        context.plan_id, context.plan_id, provider_identity,
        provider_version, PlanCriticStatus.SUCCEEDED, utc_now(),
        raw["summary"], raw["overall_risk"], tuple(findings),
        context.input_fingerprint, None,
    )
    validate_plan_critic_result(
        result,max_findings=max_findings,max_summary_chars=max_summary_chars,
        max_finding_chars=max_finding_chars,max_output_bytes=max_output_bytes,
    )
    return result


def validate_plan_critic_result(
    result: PlanCriticResult,
    context: Optional[PlanCriticContext] = None,
    *,
    max_findings: int = 200,
    max_summary_chars: int = 10000,
    max_finding_chars: int = 10000,
    max_output_bytes: int = 2 * 1024 * 1024,
) -> None:
    if (
        result.schema_version != 1
        or not isinstance(result.critic_id, str)
        or not re.fullmatch(r"critic_[0-9a-f]{32}", result.critic_id)
        or not _safe_id(result.goal_id)
        or not _safe_id(result.plan_id)
        or result.proposal_id != result.plan_id
        or not _safe_id(result.provider_identity)
        or not isinstance(result.provider_version, str)
        or not result.provider_version
        or len(result.provider_version) > 128
        or not isinstance(result.created_at, str)
        or not result.created_at
        or len(result.created_at) > 128
        or not isinstance(result.input_fingerprint, str)
        or not FINGERPRINT.fullmatch(result.input_fingerprint)
        or not isinstance(result.status, PlanCriticStatus)
        or not isinstance(result.findings, tuple)
        or len(result.findings) > max_findings
        or result.overall_risk not in ALLOWED_SEVERITIES
    ):
        raise PlanCriticError("critic_result_invalid")
    try:
        result_size = len(
            json.dumps(
                result.to_dict(), sort_keys=True, separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8", errors="strict")
        )
    except (AttributeError, TypeError, ValueError, UnicodeError) as error:
        raise PlanCriticError("critic_result_serialization_invalid") from error
    if result_size > max_output_bytes:
        raise PlanCriticError("critic_result_size_exceeded")
    _text(result.summary, "summary", max_summary_chars)
    if result.status == PlanCriticStatus.SUCCEEDED:
        if result.failure_reason is not None:
            raise PlanCriticError("successful_critic_has_failure")
    elif (
        not isinstance(result.failure_reason, str)
        or not result.failure_reason
        or len(result.failure_reason) > 500
        or result.findings
    ):
        raise PlanCriticError("failed_critic_evidence_invalid")
    ids = set()
    for finding in result.findings:
        if finding.finding_id in ids:
            raise PlanCriticError("critic_finding_id_duplicate")
        ids.add(finding.finding_id)
        _validate_finding(finding,max_chars=max_finding_chars)
    if context is not None and (
        result.goal_id != context.goal_id
        or result.plan_id != context.plan_id
        or result.input_fingerprint != context.input_fingerprint
    ):
        raise PlanCriticError("critic_result_input_binding_mismatch")
    if context is not None:
        known_tasks = set(context.known_task_keys)
        known_epics = set(context.known_epic_keys)
        known_edges = set(context.known_dependency_edges)
        for finding in result.findings:
            if not set(finding.affected_task_keys) <= known_tasks:
                raise PlanCriticError("critic_task_reference_unknown")
            if not set(finding.affected_epic_keys) <= known_epics:
                raise PlanCriticError("critic_epic_reference_unknown")
            if not {
                (edge.prerequisite_task_key, edge.dependent_task_key)
                for edge in finding.affected_dependency_edges
            } <= known_edges:
                raise PlanCriticError("critic_dependency_reference_unknown")


def _parse_finding(
    raw: object,
    index: int,
    context: PlanCriticContext,
    max_chars: int,
) -> PlanCriticFinding:
    required = {
        "severity", "category", "title", "description",
        "affected_epic_keys", "affected_task_keys", "recommendation",
    }
    optional = {"affected_dependency_edges"}
    if not isinstance(raw, dict) or not required <= set(raw) or set(raw) - required - optional:
        raise PlanCriticError("critic_finding_schema_invalid")
    if (
        not isinstance(raw["severity"], str)
        or raw["severity"] not in ALLOWED_SEVERITIES
    ):
        raise PlanCriticError("critic_finding_severity_invalid")
    if (
        not isinstance(raw["category"], str)
        or raw["category"] not in ALLOWED_CATEGORIES
    ):
        raise PlanCriticError("critic_finding_category_invalid")
    _text(raw["title"], "title", min(300, max_chars))
    _text(raw["description"], "description", max_chars)
    _text(raw["recommendation"], "recommendation", max_chars)
    epic_keys = _references(raw["affected_epic_keys"], context.known_epic_keys, "epic")
    task_keys = _references(raw["affected_task_keys"], context.known_task_keys, "task")
    raw_edges = raw.get("affected_dependency_edges", [])
    if not isinstance(raw_edges, list) or len(raw_edges) > 100:
        raise PlanCriticError("critic_dependency_references_invalid")
    edges = []
    for edge in raw_edges:
        if not isinstance(edge, dict) or set(edge) != {"prerequisite_task_key", "dependent_task_key"}:
            raise PlanCriticError("critic_dependency_reference_schema_invalid")
        pair = (edge["prerequisite_task_key"], edge["dependent_task_key"])
        if not all(_safe_id(item) for item in pair):
            raise PlanCriticError("critic_dependency_reference_invalid")
        if pair not in context.known_dependency_edges:
            raise PlanCriticError("critic_dependency_reference_unknown")
        edges.append(PlanCriticEdgeReference(*pair))
    digest = hashlib.sha256(
        json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        + f":{index}".encode("ascii")
    ).hexdigest()[:32]
    finding = PlanCriticFinding(
        f"finding_{digest}", raw["severity"], raw["category"], raw["title"],
        raw["description"], epic_keys, task_keys, tuple(edges),
        raw["recommendation"],
    )
    _validate_finding(finding, max_chars=max_chars)
    return finding


def _validate_finding(finding: PlanCriticFinding, max_chars: int = 10000) -> None:
    if (
        not isinstance(finding, PlanCriticFinding)
        or not isinstance(finding.finding_id, str)
        or not re.fullmatch(r"finding_[0-9a-f]{32}", finding.finding_id)
        or finding.severity not in ALLOWED_SEVERITIES
        or finding.category not in ALLOWED_CATEGORIES
        or not isinstance(finding.affected_epic_keys, tuple)
        or not isinstance(finding.affected_task_keys, tuple)
        or not isinstance(finding.affected_dependency_edges, tuple)
        or len(finding.affected_epic_keys) > 100
        or len(finding.affected_task_keys) > 100
        or len(finding.affected_dependency_edges) > 100
        or len(set(finding.affected_epic_keys)) != len(finding.affected_epic_keys)
        or len(set(finding.affected_task_keys)) != len(finding.affected_task_keys)
        or len(set(finding.affected_dependency_edges)) != len(finding.affected_dependency_edges)
        or any(
            not isinstance(item, str) or not SAFE_ID.fullmatch(item)
            for item in (*finding.affected_epic_keys, *finding.affected_task_keys)
        )
        or any(
            not isinstance(edge, PlanCriticEdgeReference)
            or not _safe_id(edge.prerequisite_task_key)
            or not _safe_id(edge.dependent_task_key)
            for edge in finding.affected_dependency_edges
        )
    ):
        raise PlanCriticError("critic_finding_invalid")
    _text(finding.title, "title", min(300, max_chars))
    _text(finding.description, "description", max_chars)
    _text(finding.recommendation, "recommendation", max_chars)


def _references(value: object, known: Tuple[str, ...], kind: str) -> Tuple[str, ...]:
    if (
        not isinstance(value, list)
        or len(value) > 100
        or any(not isinstance(item, str) for item in value)
        or len(value) != len(set(value))
    ):
        raise PlanCriticError(f"critic_{kind}_references_invalid")
    if not set(value) <= set(known):
        raise PlanCriticError(f"critic_{kind}_reference_unknown")
    return tuple(value)


def _text(value: object, name: str, limit: int) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or "```" in value
        or "#!" in value
        or EXECUTABLE_LINE.search(value)
        or any(ord(character) < 32 and character not in "\n\r\t" for character in value)
    ):
        suffix = "executable_content" if isinstance(value, str) and (
            "```" in value or "#!" in value or EXECUTABLE_LINE.search(value)
        ) else "invalid"
        raise PlanCriticError(f"critic_{name}_{suffix}")
    return value


def _bounded_failure(reason: object) -> str:
    value = "".join(
        character if ord(character) >= 32 else " " for character in str(reason)
    ).strip() or "critic_failed"
    return value[:500]


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise PlanCriticError("critic_output_duplicate_key")
        value[key] = item
    return value


def _safe_id(value: object) -> bool:
    return isinstance(value, str) and SAFE_ID.fullmatch(value) is not None
