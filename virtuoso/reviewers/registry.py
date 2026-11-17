"""Strict advisory reviewer registry, separate from task routing."""

import importlib
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple, Type

from virtuoso.core.advisory_review import AdvisoryReviewer
from virtuoso.process import construct_with_runner


KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


class ReviewerConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ReviewerDefinition:
    name: str
    agent_key: str
    adapter_path: str
    enabled: bool
    executable: str
    arguments: Tuple[str, ...]
    timeout_seconds: float
    version: str
    max_findings: int = 50
    max_summary_chars: int = 2000
    max_finding_chars: int = 2000
    max_patch_bytes: int = 256 * 1024
    priority: int = 50


class ReviewerRegistry:
    def use_process_runner(self, runner) -> None:
        """Run CLI adapters created from now on through ``runner``."""
        self._process_runner = runner

    def __init__(
        self,
        definitions: Iterable[ReviewerDefinition] = (),
        *,
        default_reviewer: Optional[str] = None,
    ) -> None:
        self.default_reviewer = default_reviewer
        self._definitions: Dict[str, ReviewerDefinition] = {}
        self._instances: Dict[str, AdvisoryReviewer] = {}
        for definition in definitions:
            self._validate(definition)
            if definition.name in self._definitions:
                raise ReviewerConfigError(f"Duplicate reviewer: {definition.name}")
            self._definitions[definition.name] = definition
        if default_reviewer is not None:
            selected = self._definitions.get(default_reviewer)
            if selected is None or not selected.enabled:
                raise ReviewerConfigError("Default reviewer is unknown or disabled")

    @classmethod
    def from_file(cls, path: Path) -> "ReviewerRegistry":
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ReviewerConfigError(f"Cannot read reviewer config {path}: {error}") from error
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            raise ReviewerConfigError("Reviewer config schema_version must be 1")
        if set(payload) - {"schema_version", "default_reviewer", "reviewers"}:
            raise ReviewerConfigError("Reviewer config contains unknown fields")
        raw = payload.get("reviewers")
        if not isinstance(raw, dict):
            raise ReviewerConfigError("Reviewer config reviewers must be an object")
        allowed = {
            "agent_key", "adapter", "enabled", "executable", "arguments",
            "timeout_seconds", "version", "max_findings", "max_summary_chars",
            "max_finding_chars", "max_patch_bytes", "priority",
        }
        definitions = []
        for name, values in raw.items():
            if not isinstance(values, dict) or set(values) - allowed:
                raise ReviewerConfigError(f"Invalid reviewer definition: {name}")
            arguments = values.get("arguments")
            if not isinstance(arguments, list) or not all(isinstance(item, str) for item in arguments):
                raise ReviewerConfigError(f"Reviewer {name} arguments must be strings")
            if arguments.count("{prompt}") != 1:
                raise ReviewerConfigError(f"Reviewer {name} requires one prompt placeholder")
            try:
                definitions.append(
                    ReviewerDefinition(
                        name=name,
                        agent_key=_string(values, "agent_key", name),
                        adapter_path=_string(values, "adapter", name),
                        enabled=values.get("enabled", False),
                        executable=_string(values, "executable", name),
                        arguments=tuple(arguments),
                        timeout_seconds=float(values.get("timeout_seconds", 60)),
                        version=_string(values, "version", name),
                        priority=values.get("priority", 50),
                        max_findings=int(values.get("max_findings", 50)),
                        max_summary_chars=int(values.get("max_summary_chars", 2000)),
                        max_finding_chars=int(values.get("max_finding_chars", 2000)),
                        max_patch_bytes=int(values.get("max_patch_bytes", 256 * 1024)),
                    )
                )
            except (TypeError, ValueError) as error:
                raise ReviewerConfigError(f"Invalid reviewer {name}: {error}") from error
        return cls(definitions, default_reviewer=payload.get("default_reviewer"))

    def keys(self, *, enabled_only: bool = True) -> Tuple[str, ...]:
        return tuple(
            key for key, value in self._definitions.items()
            if value.enabled or not enabled_only
        )

    def definitions(self, *, enabled_only: bool = True) -> Tuple[ReviewerDefinition, ...]:
        return tuple(self._definitions[key] for key in self.keys(enabled_only=enabled_only))

    def definition(self, name: Optional[str] = None) -> ReviewerDefinition:
        key = name or self.default_reviewer
        if not key:
            raise ReviewerConfigError("No advisory reviewer is configured")
        definition = self._definitions.get(key)
        if definition is None or not definition.enabled:
            raise ReviewerConfigError(f"Reviewer is unavailable: {key}")
        return definition

    def get(self, name: Optional[str] = None) -> AdvisoryReviewer:
        definition = self.definition(name)
        if definition.name not in self._instances:
            adapter = _load(definition.adapter_path)
            self._instances[definition.name] = construct_with_runner(adapter, definition, getattr(self, "_process_runner", None))
        return self._instances[definition.name]

    def register_instance(self, definition: ReviewerDefinition, reviewer: AdvisoryReviewer) -> None:
        self._validate(definition)
        self._definitions[definition.name] = definition
        self._instances[definition.name] = reviewer

    def provider_status(self, name: str) -> tuple[bool, str]:
        """Validate the argv-only provider contract without invoking a reviewer."""
        try:
            definition = self._definitions[name]
        except KeyError:
            return False, "unknown_reviewer"
        if not definition.enabled:
            return False, "reviewer_disabled"
        if definition.arguments.count("{prompt}") != 1:
            return False, "reviewer_prompt_contract_invalid"
        # Explicitly injected adapters are already constructed test/local providers.
        if name in self._instances:
            return True, "configured_instance"
        if not shutil.which(definition.executable):
            return False, "reviewer_executable_unavailable"
        return True, "provider_contract_valid"

    @staticmethod
    def _validate(definition: ReviewerDefinition) -> None:
        if not KEY.fullmatch(definition.name) or not KEY.fullmatch(definition.agent_key):
            raise ReviewerConfigError("Reviewer or agent key is invalid")
        if not isinstance(definition.enabled, bool):
            raise ReviewerConfigError("Reviewer enabled must be boolean")
        if not 0 < definition.timeout_seconds <= 300:
            raise ReviewerConfigError("Reviewer timeout must be between 0 and 300")
        if definition.arguments.count("{prompt}") != 1:
            raise ReviewerConfigError("Reviewer requires one prompt placeholder")
        if isinstance(definition.priority, bool) or not isinstance(
            definition.priority, int
        ) or not 0 <= definition.priority <= 100:
            raise ReviewerConfigError("Reviewer priority must be an integer from 0 to 100")
        for value, limit, name in (
            (definition.max_findings, 200, "max_findings"),
            (definition.max_summary_chars, 10000, "max_summary_chars"),
            (definition.max_finding_chars, 10000, "max_finding_chars"),
            (definition.max_patch_bytes, 2 * 1024 * 1024, "max_patch_bytes"),
        ):
            if isinstance(value, bool) or not 0 < value <= limit:
                raise ReviewerConfigError(f"Reviewer {name} is out of range")


def _load(path: str) -> Type[AdvisoryReviewer]:
    try:
        module, name = path.split(":", 1)
        selected = getattr(importlib.import_module(module), name)
    except (ValueError, ImportError, AttributeError) as error:
        raise ReviewerConfigError(f"Cannot load reviewer adapter {path}: {error}") from error
    if not isinstance(selected, type) or not issubclass(selected, AdvisoryReviewer):
        raise ReviewerConfigError("Reviewer adapter does not implement AdvisoryReviewer")
    return selected


def _string(values, field, name):
    value = values.get(field)
    if not isinstance(value, str) or not value:
        raise ReviewerConfigError(f"Reviewer {name} {field} must be a string")
    return value
