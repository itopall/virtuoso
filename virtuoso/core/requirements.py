"""Deterministic task-requirement resolution port and current implementation."""

import uuid
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Optional, Tuple

from virtuoso.agents.capabilities import AgentTaskCapability


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class RequirementSource:
    field: str
    value: str
    source: str


@dataclass(frozen=True)
class TaskRequirementContext:
    task_id: str
    project: str
    outer_attempt: int
    required_capabilities: Tuple[AgentTaskCapability, ...] = ()
    preferred_capabilities: Tuple[AgentTaskCapability, ...] = ()
    excluded_agents: Tuple[str, ...] = ()
    accepted_advisory_id: Optional[str] = None


@dataclass(frozen=True)
class ResolvedTaskRequirements:
    schema_version: int
    resolution_id: str
    task_id: str
    project: str
    outer_attempt: int
    required_capabilities: Tuple[AgentTaskCapability, ...]
    preferred_capabilities: Tuple[AgentTaskCapability, ...]
    excluded_agents: Tuple[str, ...]
    preferred_agents: Tuple[str, ...]
    sources: Tuple[RequirementSource, ...]
    policy_fingerprint: Optional[str]
    created_at: str
    composition_version: int = 1
    event_id: str = field(default_factory=lambda: f"event_{uuid.uuid4().hex}")

    def to_dict(self) -> dict:
        payload = asdict(self)
        payload["required_capabilities"] = [
            item.value for item in self.required_capabilities
        ]
        payload["preferred_capabilities"] = [
            item.value for item in self.preferred_capabilities
        ]
        payload["sources"] = [asdict(item) for item in self.sources]
        return payload

    @classmethod
    def from_dict(cls, payload: dict) -> "ResolvedTaskRequirements":
        values = dict(payload)
        values.setdefault("composition_version", 1)
        values["required_capabilities"] = tuple(
            AgentTaskCapability(item)
            for item in values.get("required_capabilities", ())
        )
        values["preferred_capabilities"] = tuple(
            AgentTaskCapability(item)
            for item in values.get("preferred_capabilities", ())
        )
        values["excluded_agents"] = tuple(values.get("excluded_agents", ()))
        values["preferred_agents"] = tuple(values.get("preferred_agents", ()))
        values["sources"] = tuple(
            RequirementSource(**item) for item in values.get("sources", ())
        )
        return cls(**values)


class TaskRequirementResolver(ABC):
    @abstractmethod
    def resolve(self, context: TaskRequirementContext) -> ResolvedTaskRequirements:
        raise NotImplementedError


class CompositeTaskRequirementResolver(TaskRequirementResolver):
    """Merge explicit metadata, project policy, then a safe empty-input default."""

    def __init__(self, policy_loader) -> None:
        self.policy_loader = policy_loader

    def resolve(self, context: TaskRequirementContext) -> ResolvedTaskRequirements:
        policy = self.policy_loader.load()
        required = _ordered_union(
            policy.required_capabilities, context.required_capabilities
        )
        sources = []
        for item in policy.required_capabilities:
            sources.append(RequirementSource("required_capabilities", item.value, "project_policy"))
        task_source = (
            f"accepted_advisory:{context.accepted_advisory_id}"
            if context.accepted_advisory_id
            else "task_metadata"
        )
        for item in context.required_capabilities:
            sources.append(RequirementSource("required_capabilities", item.value, task_source))
        if not required:
            required = (AgentTaskCapability.CODE_MODIFY,)
            sources.append(
                RequirementSource("required_capabilities", "code.modify", "system_default")
            )
        preferred = _ordered_union(
            policy.preferred_capabilities, context.preferred_capabilities
        )
        for item in policy.preferred_capabilities:
            sources.append(RequirementSource("preferred_capabilities", item.value, "project_policy"))
        for item in context.preferred_capabilities:
            sources.append(RequirementSource("preferred_capabilities", item.value, task_source))
        excluded = _ordered_union(policy.excluded_agents, context.excluded_agents)
        for item in policy.excluded_agents:
            sources.append(RequirementSource("excluded_agents", item, "project_policy"))
        for item in context.excluded_agents:
            sources.append(RequirementSource("excluded_agents", item, "task_metadata"))
        for item in policy.preferred_agents:
            sources.append(RequirementSource("preferred_agents", item, "project_policy"))
        if context.accepted_advisory_id:
            sources.append(
                RequirementSource(
                    "accepted_advisory",
                    context.accepted_advisory_id,
                    f"accepted_advisory:{context.accepted_advisory_id}",
                )
            )
        return ResolvedTaskRequirements(
            schema_version=1,
            resolution_id=f"requirement_{uuid.uuid4().hex}",
            task_id=context.task_id,
            project=context.project,
            outer_attempt=context.outer_attempt,
            required_capabilities=required,
            preferred_capabilities=preferred,
            excluded_agents=excluded,
            preferred_agents=policy.preferred_agents,
            sources=tuple(_unique_sources(sources)),
            policy_fingerprint=policy.fingerprint,
            created_at=_utc_now(),
        )


def _ordered_union(*groups):
    return tuple(dict.fromkeys(item for group in groups for item in group))


def _unique_sources(sources):
    seen = set()
    for source in sources:
        key = (source.field, source.value, source.source)
        if key not in seen:
            seen.add(key)
            yield source
