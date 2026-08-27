"""Deterministic, explainable initial agent routing."""

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Optional, Tuple

from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentRegistry
from virtuoso.agents.roles import AgentRole


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RoutingMode(str):
    EXPLICIT = "explicit"
    AUTOMATIC = "automatic"


@dataclass(frozen=True)
class RoutingRequest:
    task_id: str
    project: str
    requested_agent: str
    required_capabilities: Tuple[AgentTaskCapability, ...]
    preferred_capabilities: Tuple[AgentTaskCapability, ...] = ()
    excluded_agents: Tuple[str, ...] = ()
    preferred_agents: Tuple[str, ...] = ()
    requirement_resolution_id: Optional[str] = None
    preferred_roles: Tuple[AgentRole, ...] = ()

    @classmethod
    def from_requirements(
        cls, requested_agent: str, requirements
    ) -> "RoutingRequest":
        """Translate resolved requirements without exposing their provenance to routing."""
        return cls(
            task_id=requirements.task_id,
            project=requirements.project,
            requested_agent=requested_agent,
            required_capabilities=requirements.required_capabilities,
            preferred_capabilities=requirements.preferred_capabilities,
            excluded_agents=requirements.excluded_agents,
            preferred_agents=requirements.preferred_agents,
            requirement_resolution_id=requirements.resolution_id,
        )


@dataclass(frozen=True)
class RoutingCandidate:
    agent: str
    eligible: bool
    available: bool
    matched_required: Tuple[str, ...]
    missing_required: Tuple[str, ...]
    matched_preferred: Tuple[str, ...]
    preferred_agent: bool
    matched_roles: Tuple[str, ...]
    priority: int
    score: int
    reason: str

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict) -> "RoutingCandidate":
        values = dict(payload)
        for name in ("matched_required", "missing_required", "matched_preferred", "matched_roles"):
            values[name] = tuple(values.get(name, ()))
        values.setdefault("preferred_agent", False)
        return cls(**values)


@dataclass(frozen=True)
class RoutingDecision:
    schema_version: int
    routing_id: str
    task_id: str
    project: str
    attempt: int
    selected_agent: Optional[str]
    mode: str
    required_capabilities: Tuple[str, ...]
    preferred_capabilities: Tuple[str, ...]
    excluded_agents: Tuple[str, ...]
    preferred_agents: Tuple[str, ...]
    preferred_roles: Tuple[str, ...]
    requirement_resolution_id: Optional[str]
    matched_capabilities: Tuple[str, ...]
    candidate_scores: Tuple[RoutingCandidate, ...]
    reason: str
    created_at: str
    event_id: str = field(default_factory=lambda: f"event_{uuid.uuid4().hex}")

    @property
    def succeeded(self) -> bool:
        return self.selected_agent is not None

    def to_dict(self) -> dict:
        payload = asdict(self)
        payload["candidate_scores"] = [item.to_dict() for item in self.candidate_scores]
        return payload

    @classmethod
    def from_dict(cls, payload: dict) -> "RoutingDecision":
        values = dict(payload)
        for name in (
            "required_capabilities",
            "preferred_capabilities",
            "excluded_agents",
            "matched_capabilities",
            "preferred_agents",
            "preferred_roles",
        ):
            values[name] = tuple(values.get(name, ()))
        values["candidate_scores"] = tuple(
            RoutingCandidate.from_dict(item) for item in values.get("candidate_scores", ())
        )
        values.setdefault("requirement_resolution_id", None)
        return cls(**values)


class AgentRouter:
    """Routes only from declared metadata; task prose is never inspected."""

    def __init__(self, registry: AgentRegistry) -> None:
        self.registry = registry

    def route(self, request: RoutingRequest, *, attempt: int) -> RoutingDecision:
        mode = (
            RoutingMode.AUTOMATIC
            if request.requested_agent == "auto"
            else RoutingMode.EXPLICIT
        )
        candidates = tuple(
            self._candidate(
                definition,
                request,
                mode,
                evaluate=(
                    mode == RoutingMode.AUTOMATIC
                    or definition.key == request.requested_agent
                ),
            )
            for definition in self.registry.definitions(enabled_only=False)
        )
        selected = None
        reason = "no_eligible_agent"
        matched: Tuple[str, ...] = ()
        if mode == RoutingMode.EXPLICIT:
            candidate = next(
                (item for item in candidates if item.agent == request.requested_agent),
                None,
            )
            if candidate is not None and candidate.eligible:
                selected = candidate.agent
                matched = candidate.matched_required + candidate.matched_preferred
                reason = candidate.reason
            elif candidate is not None:
                if candidate.missing_required:
                    reason = (
                        f"requested agent {candidate.agent} does not satisfy required "
                        f"capabilities: {', '.join(candidate.missing_required)}"
                    )
                else:
                    reason = f"requested agent {candidate.agent} is {candidate.reason}"
        else:
            eligible = [item for item in candidates if item.eligible]
            if eligible:
                # score desc, then stable key asc. No randomness or runtime history.
                eligible.sort(key=lambda item: (-item.score, item.agent))
                chosen = eligible[0]
                selected = chosen.agent
                matched = chosen.matched_required + chosen.matched_preferred
                reason = chosen.reason
        return RoutingDecision(
            schema_version=1,
            routing_id=f"routing_{uuid.uuid4().hex}",
            task_id=request.task_id,
            project=request.project,
            attempt=attempt,
            selected_agent=selected,
            mode=mode,
            required_capabilities=tuple(item.value for item in request.required_capabilities),
            preferred_capabilities=tuple(item.value for item in request.preferred_capabilities),
            excluded_agents=request.excluded_agents,
            preferred_agents=request.preferred_agents,
            preferred_roles=tuple(item.value for item in request.preferred_roles),
            requirement_resolution_id=request.requirement_resolution_id,
            matched_capabilities=tuple(dict.fromkeys(matched)),
            candidate_scores=candidates,
            reason=reason,
            created_at=_utc_now(),
        )

    def _candidate(
        self,
        definition,
        request: RoutingRequest,
        mode: str,
        *,
        evaluate: bool,
    ) -> RoutingCandidate:
        capabilities = set(definition.capabilities)
        required = set(request.required_capabilities)
        preferred = set(request.preferred_capabilities)
        matched_required = tuple(sorted(item.value for item in required & capabilities))
        missing_required = tuple(sorted(item.value for item in required - capabilities))
        matched_preferred = tuple(sorted(item.value for item in preferred & capabilities))
        preferred_agent = definition.key in request.preferred_agents
        matched_roles=tuple(sorted(item.value for item in set(definition.roles)&set(request.preferred_roles)))
        available = False
        probe_reason = None
        workspace_access_supported = True
        if definition.enabled and evaluate:
            workspace_access_supported = self.registry.supports_workspace_access(
                definition.key, request.required_capabilities
            )
            probe = self.registry.detect(definition.key)
            available = bool(probe.available and probe.supported)
            probe_reason = "unsupported" if probe.available else "unavailable"
            if available and not workspace_access_supported:
                available = False
                probe_reason = "workspace_write_unavailable"
        excluded = definition.key in request.excluded_agents
        eligible = (
            definition.enabled
            and available
            and workspace_access_supported
            and not excluded
            and not missing_required
        )
        score = (
            len(matched_preferred) * 1000
            + (101 if preferred_agent else 0)
            + len(matched_roles) * 250
            + definition.priority
        )
        if not evaluate:
            reason = "not evaluated in explicit mode"
        elif not definition.enabled:
            reason = "disabled"
        elif excluded:
            reason = "excluded"
        elif not available:
            reason = (probe_reason or "unavailable")[:160]
        elif missing_required:
            reason = "missing " + ", ".join(missing_required)
        else:
            reason = (
                f"matched {len(matched_required)} required, "
                f"{len(matched_preferred)} preferred; "
                f"preferred agent {'yes' if preferred_agent else 'no'}; "
                f"roles {', '.join(matched_roles) or 'none'}; "
                f"priority {definition.priority}"
            )
        return RoutingCandidate(
            agent=definition.key,
            eligible=eligible,
            available=available,
            matched_required=matched_required,
            missing_required=missing_required,
            matched_preferred=matched_preferred,
            preferred_agent=preferred_agent,
            matched_roles=matched_roles,
            priority=definition.priority,
            score=score,
            reason=reason[:200],
        )
