"""Config-driven agent discovery and adapter loading."""

import importlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple, Type

from .base import AgentCapability, BaseAgentAdapter
from .capabilities import (
    DEFAULT_TASK_CAPABILITIES,
    AgentTaskCapability,
    parse_agent_capabilities,
)
from .roles import AgentRole, parse_agent_roles


class AgentConfigError(ValueError):
    pass


@dataclass(frozen=True)
class AgentDefinition:
    key: str
    adapter_path: str
    display_name: str
    enabled: bool
    executable: str
    timeout_seconds: float
    fallback: List[str] = field(default_factory=list)
    fallback_on: List[str] = field(default_factory=list)
    capabilities: Tuple[AgentTaskCapability, ...] = DEFAULT_TASK_CAPABILITIES
    priority: int = 50
    roles: Tuple[AgentRole, ...] = ()


class AgentRegistry:
    def __init__(
        self,
        definitions: Iterable[AgentDefinition],
        *,
        default_agent: str,
    ) -> None:
        self.default_agent = default_agent
        self._definitions: Dict[str, AgentDefinition] = {}
        self._adapters: Dict[str, BaseAgentAdapter] = {}
        for definition in definitions:
            if definition.key in self._definitions:
                raise AgentConfigError(f"Duplicate agent key: {definition.key}")
            self._validate_definition(definition)
            self._definitions[definition.key] = definition
        if default_agent not in self._definitions:
            raise AgentConfigError(f"Unknown default agent: {default_agent}")
        if not self._definitions[default_agent].enabled:
            raise AgentConfigError(f"Default agent is disabled: {default_agent}")
        for definition in self._definitions.values():
            unknown_fallbacks = set(definition.fallback) - self._definitions.keys()
            if unknown_fallbacks:
                raise AgentConfigError(
                    f"Agent {definition.key} has unknown fallbacks: "
                    f"{', '.join(sorted(unknown_fallbacks))}"
                )

    @classmethod
    def from_file(cls, path: Path) -> "AgentRegistry":
        config_path = Path(path)
        try:
            with config_path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError) as error:
            raise AgentConfigError(f"Cannot read agent config {path}: {error}") from error
        if payload.get("schema_version") != 1:
            raise AgentConfigError("Agent config schema_version must be 1")
        raw_agents = payload.get("agents")
        if not isinstance(raw_agents, dict) or not raw_agents:
            raise AgentConfigError("Agent config must contain a non-empty agents object")

        definitions = []
        for key, values in raw_agents.items():
            if not isinstance(values, dict):
                raise AgentConfigError(f"Agent {key} config must be an object")
            try:
                definition = AgentDefinition(
                    key=key,
                    adapter_path=_required_string(values, "adapter", key),
                    display_name=values.get("display_name", key),
                    enabled=values.get("enabled", True),
                    executable=_required_string(values, "executable", key),
                    timeout_seconds=float(values.get("timeout_seconds", 900)),
                    fallback=_string_list(values.get("fallback", []), "fallback", key),
                    fallback_on=_string_list(
                        values.get("fallback_on", []), "fallback_on", key
                    ),
                    capabilities=parse_agent_capabilities(
                        values.get(
                            "capabilities",
                            [item.value for item in DEFAULT_TASK_CAPABILITIES],
                        ),
                        field_name=f"agent {key} capabilities",
                    ),
                    priority=values.get("priority", 50),
                    roles=parse_agent_roles(
                        values.get("roles", ()), field_name=f"agent {key} roles"
                    ),
                )
            except (TypeError, ValueError) as error:
                raise AgentConfigError(f"Invalid agent {key}: {error}") from error
            if not isinstance(definition.enabled, bool):
                raise AgentConfigError(f"Agent {key} enabled must be boolean")
            if definition.timeout_seconds <= 0:
                raise AgentConfigError(f"Agent {key} timeout_seconds must be positive")
            definitions.append(definition)
        return cls(definitions, default_agent=payload.get("default_agent", ""))

    def keys(self, *, enabled_only: bool = True) -> List[str]:
        return [
            key
            for key, definition in self._definitions.items()
            if definition.enabled or not enabled_only
        ]

    def definitions(self, *, enabled_only: bool = True) -> List[AgentDefinition]:
        return [self._definitions[key] for key in self.keys(enabled_only=enabled_only)]

    def get_definition(self, key: str) -> AgentDefinition:
        try:
            definition = self._definitions[key]
        except KeyError as error:
            raise KeyError(f"Unknown agent: {key}") from error
        if not definition.enabled:
            raise KeyError(f"Agent is disabled: {key}")
        return definition

    def get(self, key: str) -> BaseAgentAdapter:
        definition = self.get_definition(key)
        if key not in self._adapters:
            adapter_class = _load_adapter(definition.adapter_path)
            self._adapters[key] = adapter_class(
                key=definition.key,
                display_name=definition.display_name,
                executable=definition.executable,
                timeout_seconds=definition.timeout_seconds,
            )
        return self._adapters[key]

    def detect(self, key: str):
        """Return the adapter's existing normalized executable probe result."""
        adapter = self.get(key)
        detect = getattr(adapter, "detect", None)
        if detect is None:
            # Backward compatibility for explicitly injected legacy adapters.
            # Config-loaded adapters must still satisfy BaseAgentAdapter.
            return AgentCapability(
                available=True,
                executable="configured-instance",
                version=None,
                supported=True,
                reason="legacy configured adapter instance",
            )
        return detect()

    def supports(
        self, key: str, required: Iterable[AgentTaskCapability]
    ) -> bool:
        definition = self.get_definition(key)
        return set(required).issubset(definition.capabilities)

    def register_instance(
        self, definition: AgentDefinition, adapter: BaseAgentAdapter
    ) -> None:
        self._validate_definition(definition)
        self._definitions[definition.key] = definition
        self._adapters[definition.key] = adapter

    @staticmethod
    def _validate_definition(definition: AgentDefinition) -> None:
        try:
            parsed = parse_agent_capabilities(
                definition.capabilities,
                field_name=f"agent {definition.key} capabilities",
            )
        except ValueError as error:
            raise AgentConfigError(str(error)) from error
        if tuple(definition.capabilities) != parsed:
            raise AgentConfigError(
                f"Agent {definition.key} capabilities must be typed and unique"
            )
        try: roles=parse_agent_roles(definition.roles,field_name=f"agent {definition.key} roles")
        except ValueError as error: raise AgentConfigError(str(error)) from error
        if tuple(definition.roles)!=roles: raise AgentConfigError(f"Agent {definition.key} roles must be typed and unique")
        if isinstance(definition.priority, bool) or not isinstance(
            definition.priority, int
        ) or not 0 <= definition.priority <= 100:
            raise AgentConfigError(
                f"Agent {definition.key} priority must be an integer from 0 to 100"
            )


def _load_adapter(path: str) -> Type[BaseAgentAdapter]:
    try:
        module_name, class_name = path.split(":", 1)
        module = importlib.import_module(module_name)
        adapter_class = getattr(module, class_name)
    except (ValueError, ImportError, AttributeError) as error:
        raise AgentConfigError(f"Cannot load adapter {path}: {error}") from error
    if not isinstance(adapter_class, type) or not issubclass(
        adapter_class, BaseAgentAdapter
    ):
        raise AgentConfigError(f"Adapter is not a BaseAgentAdapter: {path}")
    return adapter_class


def _required_string(values, field_name: str, key: str) -> str:
    value = values.get(field_name)
    if not isinstance(value, str) or not value:
        raise AgentConfigError(f"Agent {key} {field_name} must be a string")
    return value


def _string_list(value, field_name: str, key: str) -> List[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise AgentConfigError(f"Agent {key} {field_name} must be a string list")
    return list(value)


def default_agent_config_path() -> Path:
    return Path(__file__).resolve().parents[2] / "config" / "agents.json"
