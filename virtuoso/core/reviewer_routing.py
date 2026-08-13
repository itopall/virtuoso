"""Deterministic advisory-reviewer selection, separate from human review."""

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Optional, Tuple

from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentRegistry
from virtuoso.reviewers.registry import ReviewerRegistry


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ReviewerSelectionMode(str):
    EXPLICIT = "explicit"
    AUTOMATIC = "automatic"


@dataclass(frozen=True)
class ReviewerSelectionRequest:
    task_id: str
    project: str
    workspace_id: str
    snapshot_commit: str
    implementing_agent: str
    requested_reviewer: str
    preferred_reviewers: Tuple[str, ...] = ()
    excluded_reviewers: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewerCandidateScore:
    reviewer: str
    agent_key: str
    eligible: bool
    enabled: bool
    available: bool
    has_review_capability: bool
    separated: bool
    preferred: bool
    priority: int
    score: int
    reason: str

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict) -> "ReviewerCandidateScore":
        return cls(**payload)


@dataclass(frozen=True)
class ReviewerSelectionDecision:
    schema_version: int
    selection_id: str
    task_id: str
    project: str
    workspace_id: str
    snapshot_commit: str
    mode: str
    selected_reviewer: Optional[str]
    implementing_agent: str
    requested_reviewer: str
    preferred_reviewers: Tuple[str, ...]
    excluded_reviewers: Tuple[str, ...]
    candidate_scores: Tuple[ReviewerCandidateScore, ...]
    reason: str
    created_at: str
    event_id: str = field(default_factory=lambda: f"event_{uuid.uuid4().hex}")
    policy_fingerprint: Optional[str] = None
    reviewer_context_version: int = 1

    @property
    def succeeded(self) -> bool:
        return self.selected_reviewer is not None

    def to_dict(self) -> dict:
        payload = asdict(self)
        payload["candidate_scores"] = [item.to_dict() for item in self.candidate_scores]
        return payload

    @classmethod
    def from_dict(cls, payload: dict) -> "ReviewerSelectionDecision":
        values = dict(payload)
        values["preferred_reviewers"] = tuple(values.get("preferred_reviewers", ()))
        values["excluded_reviewers"] = tuple(values.get("excluded_reviewers", ()))
        values["candidate_scores"] = tuple(
            ReviewerCandidateScore.from_dict(item)
            for item in values.get("candidate_scores", ())
        )
        values.setdefault("policy_fingerprint", None)
        values.setdefault("reviewer_context_version", 1)
        return cls(**values)


class ReviewerRouter:
    """Selects an advisory reviewer without interpreting task prose."""

    def __init__(self, reviewers: ReviewerRegistry, agents: AgentRegistry) -> None:
        self.reviewers = reviewers
        self.agents = agents

    def route(
        self,
        request: ReviewerSelectionRequest,
        *,
        policy_fingerprint: Optional[str] = None,
    ) -> ReviewerSelectionDecision:
        mode = (
            ReviewerSelectionMode.AUTOMATIC
            if request.requested_reviewer == "auto"
            else ReviewerSelectionMode.EXPLICIT
        )
        candidates = tuple(
            self._candidate(definition, request)
            for definition in self.reviewers.definitions(enabled_only=False)
        )
        selected = None
        reason = "no_eligible_reviewer"
        if mode == ReviewerSelectionMode.EXPLICIT:
            candidate = next(
                (item for item in candidates if item.reviewer == request.requested_reviewer),
                None,
            )
            if candidate is None:
                reason = "unknown_reviewer"
            elif candidate.eligible:
                selected = candidate.reviewer
                reason = candidate.reason
            else:
                reason = candidate.reason
        else:
            eligible = sorted(
                (item for item in candidates if item.eligible),
                key=lambda item: (-item.score, item.reviewer),
            )
            if eligible:
                selected = eligible[0].reviewer
                reason = eligible[0].reason
        return ReviewerSelectionDecision(
            schema_version=1,
            selection_id=f"reviewer_routing_{uuid.uuid4().hex}",
            task_id=request.task_id,
            project=request.project,
            workspace_id=request.workspace_id,
            snapshot_commit=request.snapshot_commit,
            mode=mode,
            selected_reviewer=selected,
            implementing_agent=request.implementing_agent,
            requested_reviewer=request.requested_reviewer,
            preferred_reviewers=request.preferred_reviewers,
            excluded_reviewers=request.excluded_reviewers,
            candidate_scores=candidates,
            reason=reason,
            created_at=_utc_now(),
            policy_fingerprint=policy_fingerprint,
        )

    @staticmethod
    def failed(
        request: ReviewerSelectionRequest,
        reason: str,
        *,
        policy_fingerprint: Optional[str] = None,
    ) -> ReviewerSelectionDecision:
        return ReviewerSelectionDecision(
            schema_version=1,
            selection_id=f"reviewer_routing_{uuid.uuid4().hex}",
            task_id=request.task_id,
            project=request.project,
            workspace_id=request.workspace_id,
            snapshot_commit=request.snapshot_commit,
            mode=(
                ReviewerSelectionMode.AUTOMATIC
                if request.requested_reviewer == "auto"
                else ReviewerSelectionMode.EXPLICIT
            ),
            selected_reviewer=None,
            implementing_agent=request.implementing_agent,
            requested_reviewer=request.requested_reviewer,
            preferred_reviewers=request.preferred_reviewers,
            excluded_reviewers=request.excluded_reviewers,
            candidate_scores=(),
            reason=reason[:500],
            created_at=_utc_now(),
            policy_fingerprint=policy_fingerprint,
        )

    def _candidate(self, definition, request) -> ReviewerCandidateScore:
        enabled = bool(definition.enabled)
        separated = definition.agent_key != request.implementing_agent
        preferred = definition.name in request.preferred_reviewers
        excluded = definition.name in request.excluded_reviewers
        available = False
        has_capability = False
        reason = "eligible"
        try:
            agent = self.agents.get_definition(definition.agent_key)
            has_capability = AgentTaskCapability.REVIEW_SUGGEST in agent.capabilities
            if enabled:
                contract_ok, contract_reason = self.reviewers.provider_status(definition.name)
                if contract_ok:
                    probe = self.agents.detect(definition.agent_key)
                    available = bool(probe.available and probe.supported)
                    if not available:
                        reason = "reviewer_agent_unavailable"
                else:
                    reason = contract_reason
        except (KeyError, ValueError, OSError):
            reason = "reviewer_agent_unavailable"
        if not enabled:
            reason = "reviewer_disabled"
        elif not separated:
            reason = "self_review_forbidden"
        elif excluded:
            reason = "reviewer_excluded"
        elif not has_capability:
            reason = "reviewer_missing_review_suggest"
        elif not available and reason == "eligible":
            reason = "reviewer_unavailable"
        eligible = enabled and separated and not excluded and has_capability and available
        score = (1000 if preferred else 0) + definition.priority
        if eligible:
            reason = (
                f"eligible; preferred={str(preferred).lower()}; "
                f"priority={definition.priority}; score={score}"
            )
        return ReviewerCandidateScore(
            reviewer=definition.name,
            agent_key=definition.agent_key,
            eligible=eligible,
            enabled=enabled,
            available=available,
            has_review_capability=has_capability,
            separated=separated,
            preferred=preferred,
            priority=definition.priority,
            score=score,
            reason=reason,
        )
