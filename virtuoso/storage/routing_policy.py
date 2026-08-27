"""Strict project-local routing policy loader."""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple

from virtuoso.agents.capabilities import AgentTaskCapability, parse_agent_capabilities
from virtuoso.agents.registry import AgentRegistry

from .project_store import ProjectStore


AGENT_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


class ProjectRoutingPolicyError(ValueError):
    pass


@dataclass(frozen=True)
class ProjectRoutingPolicy:
    schema_version: int = 1
    required_capabilities: Tuple[AgentTaskCapability, ...] = ()
    preferred_capabilities: Tuple[AgentTaskCapability, ...] = ()
    preferred_agents: Tuple[str, ...] = ()
    excluded_agents: Tuple[str, ...] = ()
    fingerprint: str | None = None

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "required_capabilities": [item.value for item in self.required_capabilities],
            "preferred_capabilities": [item.value for item in self.preferred_capabilities],
            "preferred_agents": list(self.preferred_agents),
            "excluded_agents": list(self.excluded_agents),
            "fingerprint": self.fingerprint,
        }


class ProjectRoutingPolicyLoader:
    def __init__(self, project: ProjectStore, registry: AgentRegistry) -> None:
        self.project = project
        self.registry = registry

    @property
    def path(self) -> Path:
        canonical = self.project.project_ai_dir / "routing.json"
        compatibility = self.project.state_dir / "routing.json"
        return canonical if canonical.exists() or not compatibility.exists() else compatibility

    def load(self) -> ProjectRoutingPolicy:
        if not self.path.exists():
            return ProjectRoutingPolicy()
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError) as error:
            raise ProjectRoutingPolicyError(
                f"Invalid project routing policy: {error}"
            ) from error
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            raise ProjectRoutingPolicyError("Project routing policy schema_version must be 1")
        allowed = {
            "schema_version",
            "required_capabilities",
            "preferred_capabilities",
            "preferred_agents",
            "excluded_agents",
        }
        unknown_fields = set(payload) - allowed
        if unknown_fields:
            raise ProjectRoutingPolicyError(
                "Unknown project routing policy fields: " + ", ".join(sorted(unknown_fields))
            )
        try:
            required = parse_agent_capabilities(
                payload.get("required_capabilities", ()),
                field_name="project required_capabilities",
                allow_empty=True,
            )
            preferred = parse_agent_capabilities(
                payload.get("preferred_capabilities", ()),
                field_name="project preferred_capabilities",
                allow_empty=True,
            )
            preferred_agents = self._agents(payload.get("preferred_agents", ()), "preferred_agents")
            excluded_agents = self._agents(payload.get("excluded_agents", ()), "excluded_agents")
        except ValueError as error:
            raise ProjectRoutingPolicyError(str(error)) from error
        overlap = set(preferred_agents) & set(excluded_agents)
        if overlap:
            raise ProjectRoutingPolicyError(
                "Agents cannot be preferred and excluded: " + ", ".join(sorted(overlap))
            )
        normalized = {
            "schema_version": 1,
            "required_capabilities": [item.value for item in required],
            "preferred_capabilities": [item.value for item in preferred],
            "preferred_agents": list(preferred_agents),
            "excluded_agents": list(excluded_agents),
        }
        fingerprint = "sha256:" + hashlib.sha256(
            json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return ProjectRoutingPolicy(
            required_capabilities=required,
            preferred_capabilities=preferred,
            preferred_agents=preferred_agents,
            excluded_agents=excluded_agents,
            fingerprint=fingerprint,
        )

    def _agents(self, value, field_name: str) -> Tuple[str, ...]:
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"Project {field_name} must be a string list")
        if len(value) != len(set(value)):
            raise ValueError(f"Project {field_name} contains duplicates")
        known = set(self.registry.keys(enabled_only=False))
        for item in value:
            if item == "auto" or not AGENT_KEY.fullmatch(item):
                raise ValueError(f"Invalid project agent key: {item!r}")
            if item not in known:
                raise ValueError(f"Unknown project agent: {item}")
        return tuple(value)
