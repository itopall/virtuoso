"""Strict, independently configured requirement analyzer registry."""

import importlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple, Type

from virtuoso.core.analyzer import TaskRequirementAnalyzer
from virtuoso.process import construct_with_runner


ANALYZER_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


class AnalyzerConfigError(ValueError):
    pass


@dataclass(frozen=True)
class AnalyzerDefinition:
    name: str
    adapter_path: str
    enabled: bool
    executable: str
    arguments: Tuple[str, ...]
    timeout_seconds: float
    version: str


class AnalyzerRegistry:
    def use_process_runner(self, runner) -> None:
        """Run CLI adapters created from now on through ``runner``."""
        self._process_runner = runner

    def __init__(
        self,
        definitions: Iterable[AnalyzerDefinition] = (),
        *,
        default_analyzer: Optional[str] = None,
    ) -> None:
        self.default_analyzer = default_analyzer
        self._definitions: Dict[str, AnalyzerDefinition] = {}
        self._instances: Dict[str, TaskRequirementAnalyzer] = {}
        for definition in definitions:
            self._validate_definition(definition)
            if definition.name in self._definitions:
                raise AnalyzerConfigError(f"Duplicate analyzer: {definition.name}")
            self._definitions[definition.name] = definition
        if default_analyzer is not None:
            if default_analyzer not in self._definitions:
                raise AnalyzerConfigError(f"Unknown default analyzer: {default_analyzer}")
            if not self._definitions[default_analyzer].enabled:
                raise AnalyzerConfigError(f"Default analyzer is disabled: {default_analyzer}")

    @classmethod
    def from_file(cls, path: Path) -> "AnalyzerRegistry":
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise AnalyzerConfigError(f"Cannot read analyzer config {path}: {error}") from error
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            raise AnalyzerConfigError("Analyzer config schema_version must be 1")
        allowed_root = {"schema_version", "default_analyzer", "analyzers"}
        if set(payload) - allowed_root:
            raise AnalyzerConfigError("Analyzer config contains unknown fields")
        raw = payload.get("analyzers")
        if not isinstance(raw, dict):
            raise AnalyzerConfigError("Analyzer config analyzers must be an object")
        definitions = []
        allowed_fields = {
            "adapter", "enabled", "executable", "arguments", "timeout_seconds", "version"
        }
        for name, values in raw.items():
            if not isinstance(values, dict) or set(values) - allowed_fields:
                raise AnalyzerConfigError(f"Invalid analyzer definition: {name}")
            arguments = values.get("arguments")
            if not isinstance(arguments, list) or not all(isinstance(item, str) for item in arguments):
                raise AnalyzerConfigError(f"Analyzer {name} arguments must be a string list")
            if arguments.count("{prompt}") != 1:
                raise AnalyzerConfigError(f"Analyzer {name} requires one prompt placeholder")
            try:
                definition = AnalyzerDefinition(
                    name=name,
                    adapter_path=_string(values, "adapter", name),
                    enabled=values.get("enabled", False),
                    executable=_string(values, "executable", name),
                    arguments=tuple(arguments),
                    timeout_seconds=float(values.get("timeout_seconds", 30)),
                    version=_string(values, "version", name),
                )
            except (TypeError, ValueError) as error:
                raise AnalyzerConfigError(f"Invalid analyzer {name}: {error}") from error
            definitions.append(definition)
        return cls(definitions, default_analyzer=payload.get("default_analyzer"))

    def keys(self) -> Tuple[str, ...]:
        return tuple(key for key, value in self._definitions.items() if value.enabled)

    def get(self, name: Optional[str] = None) -> TaskRequirementAnalyzer:
        key = name or self.default_analyzer
        if not key:
            raise AnalyzerConfigError("No requirement analyzer is configured")
        definition = self._definitions.get(key)
        if definition is None or not definition.enabled:
            raise AnalyzerConfigError(f"Analyzer is unavailable: {key}")
        if key not in self._instances:
            adapter = _load_adapter(definition.adapter_path)
            self._instances[key] = construct_with_runner(adapter, definition, getattr(self, "_process_runner", None))
        return self._instances[key]

    def register_instance(
        self, definition: AnalyzerDefinition, analyzer: TaskRequirementAnalyzer
    ) -> None:
        self._validate_definition(definition)
        self._definitions[definition.name] = definition
        self._instances[definition.name] = analyzer

    @staticmethod
    def _validate_definition(definition: AnalyzerDefinition) -> None:
        if not ANALYZER_KEY.fullmatch(definition.name):
            raise AnalyzerConfigError(f"Invalid analyzer name: {definition.name!r}")
        if not isinstance(definition.enabled, bool):
            raise AnalyzerConfigError("Analyzer enabled must be boolean")
        if definition.timeout_seconds <= 0 or definition.timeout_seconds > 300:
            raise AnalyzerConfigError("Analyzer timeout must be between 0 and 300 seconds")
        if definition.arguments.count("{prompt}") != 1:
            raise AnalyzerConfigError("Analyzer requires exactly one prompt placeholder")


def _load_adapter(path: str) -> Type[TaskRequirementAnalyzer]:
    try:
        module_name, class_name = path.split(":", 1)
        adapter = getattr(importlib.import_module(module_name), class_name)
    except (ValueError, ImportError, AttributeError) as error:
        raise AnalyzerConfigError(f"Cannot load analyzer adapter {path}: {error}") from error
    if not isinstance(adapter, type) or not issubclass(adapter, TaskRequirementAnalyzer):
        raise AnalyzerConfigError(f"Adapter is not a TaskRequirementAnalyzer: {path}")
    return adapter


def _string(values, field, name):
    value = values.get(field)
    if not isinstance(value, str) or not value:
        raise AnalyzerConfigError(f"Analyzer {name} {field} must be a string")
    return value
