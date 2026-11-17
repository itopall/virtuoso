"""Strict opt-in registry for advisory plan critics."""

import importlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

from virtuoso.core.plan_critic import PlanCritic
from virtuoso.process import construct_with_runner


KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
CAPABILITIES = frozenset({"plan.review", "dependency.analyze", "risk.analyze"})


class CriticConfigError(ValueError):
    pass


@dataclass(frozen=True)
class CriticDefinition:
    name: str
    adapter_path: str
    enabled: bool
    executable: str
    timeout_seconds: float
    version: str
    capabilities: Tuple[str, ...]
    max_findings: int = 50
    max_summary_chars: int = 2000
    max_finding_chars: int = 2000
    max_output_bytes: int = 256 * 1024


class CriticRegistry:
    def use_process_runner(self, runner) -> None:
        """Run CLI adapters created from now on through ``runner``."""
        self._process_runner = runner

    def __init__(self, definitions=(), *, default_critic: Optional[str] = None):
        self.default_critic = default_critic
        self._definitions = {}
        self._instances = {}
        for definition in definitions:
            self._validate(definition)
            if definition.name in self._definitions:
                raise CriticConfigError(f"Duplicate critic: {definition.name}")
            self._definitions[definition.name] = definition
        if default_critic is not None:
            selected = self._definitions.get(default_critic)
            if selected is None or not selected.enabled:
                raise CriticConfigError("Default critic is unknown or disabled")

    @classmethod
    def from_file(cls, path: Path) -> "CriticRegistry":
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise CriticConfigError(f"Cannot read critic config: {error}") from error
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != 1
            or set(payload) != {"schema_version", "default_critic", "critics"}
            or not isinstance(payload["critics"], dict)
        ):
            raise CriticConfigError("Critic config schema is invalid")
        allowed = {
            "adapter", "enabled", "executable", "timeout_seconds", "version",
            "capabilities", "max_findings", "max_summary_chars",
            "max_finding_chars", "max_output_bytes",
        }
        definitions = []
        for name, raw in payload["critics"].items():
            if not isinstance(raw, dict) or set(raw) - allowed:
                raise CriticConfigError(f"Invalid critic: {name}")
            capabilities = raw.get("capabilities")
            if not isinstance(capabilities, list) or not all(isinstance(item, str) for item in capabilities):
                raise CriticConfigError("Critic capabilities must be strings")
            definitions.append(CriticDefinition(
                name, _string(raw, "adapter"), raw.get("enabled", False),
                _string(raw, "executable"), float(raw.get("timeout_seconds", 60)),
                _string(raw, "version"), tuple(capabilities),
                int(raw.get("max_findings", 50)),
                int(raw.get("max_summary_chars", 2000)),
                int(raw.get("max_finding_chars", 2000)),
                int(raw.get("max_output_bytes", 256 * 1024)),
            ))
        return cls(definitions, default_critic=payload["default_critic"])

    def keys(self):
        return tuple(name for name, value in self._definitions.items() if value.enabled)

    def definition(self, name=None):
        key = name or self.default_critic
        if not key:
            raise CriticConfigError("Plan critic is unavailable")
        definition = self._definitions.get(key)
        if definition is None or not definition.enabled:
            raise CriticConfigError("Plan critic is unavailable")
        return definition

    def get(self, name=None):
        definition = self.definition(name)
        if definition.name not in self._instances:
            try:
                module, class_name = definition.adapter_path.split(":", 1)
                adapter = getattr(importlib.import_module(module), class_name)
            except (ValueError, ImportError, AttributeError) as error:
                raise CriticConfigError(f"Cannot load critic adapter: {error}") from error
            if not isinstance(adapter, type) or not issubclass(adapter, PlanCritic):
                raise CriticConfigError("Critic adapter does not implement PlanCritic")
            self._instances[definition.name] = construct_with_runner(adapter, definition, getattr(self, "_process_runner", None))
        return self._instances[definition.name]

    def register_instance(self, definition, instance):
        self._validate(definition)
        if not isinstance(instance, PlanCritic):
            raise CriticConfigError("Critic instance does not implement PlanCritic")
        self._definitions[definition.name] = definition
        self._instances[definition.name] = instance

    @staticmethod
    def _validate(definition):
        if (
            not KEY.fullmatch(definition.name)
            or not isinstance(definition.enabled, bool)
            or not isinstance(definition.adapter_path, str)
            or ":" not in definition.adapter_path
            or not isinstance(definition.executable, str)
            or not definition.executable
            or not isinstance(definition.version, str)
            or not definition.version
            or not 0 < definition.timeout_seconds <= 300
            or not definition.capabilities
            or "plan.review" not in definition.capabilities
            or not set(definition.capabilities) <= CAPABILITIES
            or len(definition.capabilities) != len(set(definition.capabilities))
        ):
            raise CriticConfigError("Critic definition is invalid")
        for value, limit in (
            (definition.max_findings, 200),
            (definition.max_summary_chars, 10000),
            (definition.max_finding_chars, 10000),
            (definition.max_output_bytes, 2 * 1024 * 1024),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= limit:
                raise CriticConfigError("Critic limits are invalid")


def _string(value, key):
    selected = value.get(key)
    if not isinstance(selected, str) or not selected:
        raise CriticConfigError(f"Critic {key} must be a string")
    return selected
