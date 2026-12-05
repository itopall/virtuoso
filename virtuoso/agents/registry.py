"""Config-driven agent discovery and adapter loading."""

import importlib
import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple, Type

from .base import AgentCapability, BaseAgentAdapter
from .environment import AgentEnvironmentError, AgentEnvironmentPolicy
from .capabilities import (
    DEFAULT_TASK_CAPABILITIES,
    AgentTaskCapability,
    parse_agent_capabilities,
    requires_workspace_mutation,
)
from .roles import AgentRole, parse_agent_roles
from ..process import ProcessRunner


class AgentConfigError(ValueError):
    pass


@dataclass(frozen=True)
class AgentRuntimeRequirement:
    """A config-driven executable prerequisite for an agent adapter."""

    name: str
    executable: str
    version_arguments: Tuple[str, ...] = ("--version",)
    minimum_version: Optional[str] = None


@dataclass(frozen=True)
class AgentRuntimeProbe:
    name: str
    available: bool
    executable: Optional[str]
    version: Optional[str]
    supported: bool
    reason: Optional[str] = None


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
    provisioning_mode: str = "external"
    runtime_requirements: Tuple[AgentRuntimeRequirement, ...] = ()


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
        self._process_runner: Optional[ProcessRunner] = None
        self._environment_policy: Optional[AgentEnvironmentPolicy] = None
        self._box_policy = None
        self._skill_policy = None
        self._validation_commands: tuple = ()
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
        return cls.from_mapping(payload)

    @classmethod
    def from_mapping(cls, payload) -> "AgentRegistry":
        """Build a registry from an already decoded policy document."""
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            raise AgentConfigError("Agent config schema_version must be 1")
        raw_agents = payload.get("agents")
        if not isinstance(raw_agents, dict) or not raw_agents:
            raise AgentConfigError("Agent config must contain a non-empty agents object")

        definitions = []
        for key, values in raw_agents.items():
            if not isinstance(values, dict):
                raise AgentConfigError(f"Agent {key} config must be an object")
            unknown = set(values) - {
                "adapter", "display_name", "enabled", "executable",
                "timeout_seconds", "fallback", "fallback_on", "capabilities",
                "priority", "roles", "provisioning_mode", "runtime_requirements",
            }
            if unknown:
                raise AgentConfigError(
                    f"Agent {key} has unknown fields: {', '.join(sorted(unknown))}"
                )
            enabled = values.get("enabled", True)
            if not isinstance(enabled, bool):
                raise AgentConfigError(f"Agent {key} enabled must be boolean")
            try:
                definition = AgentDefinition(
                    key=key,
                    adapter_path=_required_string(values, "adapter", key),
                    display_name=values.get("display_name", key),
                    enabled=enabled,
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
                        allow_empty=not enabled,
                    ),
                    priority=values.get("priority", 50),
                    roles=parse_agent_roles(
                        values.get("roles", ()), field_name=f"agent {key} roles"
                    ),
                    provisioning_mode=values.get("provisioning_mode", "external"),
                    runtime_requirements=_runtime_requirements(
                        values.get("runtime_requirements", ()), key
                    ),
                )
            except (TypeError, ValueError) as error:
                raise AgentConfigError(f"Invalid agent {key}: {error}") from error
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

    def use_process_runner(self, runner: Optional[ProcessRunner]) -> None:
        """Run every configured agent and its probes through ``runner``.

        Must be called before any adapter is created, so no adapter keeps a
        runner that inherits the daemon environment.
        """
        if self._adapters:
            raise AgentConfigError("Agent process runner must be set before adapters are created")
        self._process_runner = runner

    def use_environment_policy(self, policy: AgentEnvironmentPolicy) -> None:
        """Spawn every configured agent and probe under ``policy``.

        Must be called before any adapter is created. Adapters created without
        a policy still default to the secure allowlist policy.
        """
        if not isinstance(policy, AgentEnvironmentPolicy):
            raise AgentConfigError("Agent environment policy is invalid")
        if self._adapters:
            raise AgentConfigError("Agent environment policy must be set before adapters are created")
        self._environment_policy = policy

    def use_box_policy(self, policy) -> None:
        """Run every configured agent under ``policy`` (VIRTUOSO_AGENT_BOX);
        must be called before any adapter is created."""
        from virtuoso.agent_box import AgentBoxPolicy

        if not isinstance(policy, AgentBoxPolicy):
            raise AgentConfigError("Agent box policy is invalid")
        if self._adapters:
            raise AgentConfigError("Agent box policy must be set before adapters are created")
        self._box_policy = policy

    def use_skill_policy(self, policy) -> None:
        """Deliver skills to every configured agent under ``policy``
        (VIRTUOSO_AGENT_SKILL_BUNDLE); must be called before any adapter is
        created."""
        from virtuoso.skill_bundle import SkillBundlePolicy

        if not isinstance(policy, SkillBundlePolicy):
            raise AgentConfigError("Skill bundle policy is invalid")
        if self._adapters:
            raise AgentConfigError("Skill bundle policy must be set before adapters are created")
        self._skill_policy = policy

    def use_validation_commands(self, commands) -> None:
        """Hand every adapter the resolved argv of the service's validation
        checks (ADR 0035: agy's run-home allowlist is derived from them); must
        be called before any adapter is created."""
        normalized = tuple(tuple(str(part) for part in command) for command in commands)
        if any(not command for command in normalized):
            raise AgentConfigError("Validation command is empty")
        if self._adapters:
            raise AgentConfigError("Validation commands must be set before adapters are created")
        self._validation_commands = normalized

    @property
    def skill_policy(self):
        from virtuoso.skill_bundle import off

        return self._skill_policy or off()

    @property
    def box_policy(self):
        from virtuoso.agent_box import unboxed

        return self._box_policy or unboxed()

    @property
    def environment_policy(self) -> AgentEnvironmentPolicy:
        return self._environment_policy or AgentEnvironmentPolicy()

    def get(self, key: str) -> BaseAgentAdapter:
        definition = self.get_definition(key)
        if key not in self._adapters:
            adapter_class = _load_adapter(definition.adapter_path)
            options = {}
            if self._process_runner is not None:
                options["process_runner"] = self._process_runner
            if self._environment_policy is not None:
                options["environment_policy"] = self._environment_policy
            if self._box_policy is not None:
                options["box_policy"] = self._box_policy
            if self._skill_policy is not None:
                options["skill_policy"] = self._skill_policy
            adapter = adapter_class(
                key=definition.key,
                display_name=definition.display_name,
                executable=definition.executable,
                timeout_seconds=definition.timeout_seconds,
                **options,
            )
            if self._validation_commands:
                adapter.validation_commands = self._validation_commands
            self._adapters[key] = adapter
        return self._adapters[key]

    def detect(self, key: str):
        """Return the adapter's existing normalized executable probe result."""
        return self.inspect(key)[0]

    def inspect(self, key: str):
        """Probe runtime prerequisites and the adapter exactly once."""
        runtime_probes = self.probe_runtime_requirements(key)
        failed = next(
            (item for item in runtime_probes if not item.available or not item.supported),
            None,
        )
        if failed is not None:
            return (
                AgentCapability(
                    available=False,
                    executable=None,
                    version=None,
                    supported=False,
                    reason=f"Runtime requirement {failed.name} failed: {failed.reason}",
                ),
                runtime_probes,
            )
        adapter = self.get(key)
        detect = getattr(adapter, "detect", None)
        if detect is None:
            # Backward compatibility for explicitly injected legacy adapters.
            # Config-loaded adapters must still satisfy BaseAgentAdapter.
            return (
                AgentCapability(
                    available=True,
                    executable="configured-instance",
                    version=None,
                    supported=True,
                    reason="legacy configured adapter instance",
                ),
                runtime_probes,
            )
        return detect(), runtime_probes

    def probe_runtime_requirements(self, key: str) -> Tuple[AgentRuntimeProbe, ...]:
        definition = self.get_definition(key)
        return tuple(
            _probe_runtime_requirement(item, self._process_runner, self.environment_policy)
            for item in definition.runtime_requirements
        )

    def supports(
        self, key: str, required: Iterable[AgentTaskCapability]
    ) -> bool:
        definition = self.get_definition(key)
        requested = set(required)
        if not requested.issubset(definition.capabilities):
            return False
        return self.supports_workspace_access(key, requested)

    def supports_workspace_access(
        self, key: str, required: Iterable[AgentTaskCapability]
    ) -> bool:
        if not requires_workspace_mutation(required):
            return True
        adapter = self.get(key)
        if isinstance(adapter, BaseAgentAdapter):
            return adapter.bounded_workspace_write_supported
        # Explicitly injected legacy adapters are an embedding/test seam. Adapter
        # classes loaded from configuration are always BaseAgentAdapter subclasses.
        return True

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
                allow_empty=not definition.enabled,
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
        if definition.provisioning_mode not in {"external", "managed"}:
            raise AgentConfigError(
                f"Agent {definition.key} provisioning_mode must be external or managed"
            )
        names = [item.name for item in definition.runtime_requirements]
        if len(names) != len(set(names)):
            raise AgentConfigError(
                f"Agent {definition.key} runtime requirement names must be unique"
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


def _runtime_requirements(value, key: str) -> Tuple[AgentRuntimeRequirement, ...]:
    if not isinstance(value, (list, tuple)):
        raise AgentConfigError(
            f"Agent {key} runtime_requirements must be a list"
        )
    result = []
    for index, raw in enumerate(value):
        if not isinstance(raw, dict):
            raise AgentConfigError(
                f"Agent {key} runtime requirement {index} must be an object"
            )
        unknown = set(raw) - {
            "name", "executable", "version_arguments", "minimum_version"
        }
        if unknown:
            raise AgentConfigError(
                f"Agent {key} runtime requirement {index} has unknown fields: "
                f"{', '.join(sorted(unknown))}"
            )
        name = _required_string(raw, "name", key)
        executable = _required_string(raw, "executable", key)
        version_arguments = _string_list(
            raw.get("version_arguments", ["--version"]),
            "runtime version_arguments",
            key,
        )
        if not version_arguments or any(not item for item in version_arguments):
            raise AgentConfigError(
                f"Agent {key} runtime version_arguments must not be empty"
            )
        minimum = raw.get("minimum_version")
        if minimum is not None and (
            not isinstance(minimum, str) or not _version_tuple(minimum)
        ):
            raise AgentConfigError(
                f"Agent {key} runtime minimum_version must contain a numeric version"
            )
        result.append(AgentRuntimeRequirement(
            name=name,
            executable=executable,
            version_arguments=tuple(version_arguments),
            minimum_version=minimum,
        ))
    return tuple(result)


def _probe_runtime_requirement(
    requirement: AgentRuntimeRequirement,
    process_runner: Optional[ProcessRunner] = None,
    environment_policy: Optional[AgentEnvironmentPolicy] = None,
) -> AgentRuntimeProbe:
    policy = environment_policy or AgentEnvironmentPolicy()
    try:
        environment = policy.build_for_agent(None, include_credentials=False)
    except AgentEnvironmentError as error:
        return AgentRuntimeProbe(requirement.name, False, None, None, False, str(error))
    executable = (
        shutil.which(requirement.executable)
        if environment is None
        else shutil.which(requirement.executable, path=environment.get("PATH", ""))
    )
    if not executable:
        return AgentRuntimeProbe(
            requirement.name, False, None, None, False,
            f"Executable not found: {requirement.executable}",
        )
    completed = (process_runner or ProcessRunner()).run(
        [executable, *requirement.version_arguments],
        actor=f"runtime-probe:{requirement.name}",
        timeout_seconds=10,
        environment=environment,
        inherit_environment=environment is None,
        max_stdout_bytes=8192,
        max_stderr_bytes=8192,
    )
    output = (completed.stdout or completed.stderr).strip()
    version = output.splitlines()[0][:160] if output else None
    supported = completed.success
    reason = None if supported else (
        "Version probe returned non-zero"
        if completed.error_type not in {"timeout", "output_limit"}
        else f"Version probe failed: {completed.error_type}"
    )
    if supported and requirement.minimum_version:
        detected = _version_tuple(version or "")
        minimum = _version_tuple(requirement.minimum_version)
        supported = bool(detected) and _version_at_least(detected, minimum)
        if not supported:
            reason = (
                f"Detected version does not satisfy minimum "
                f"{requirement.minimum_version}"
            )
    return AgentRuntimeProbe(
        requirement.name, True, executable, version, supported, reason
    )


def _version_tuple(value: str) -> Tuple[int, ...]:
    match = re.search(r"(?<!\d)(\d+(?:\.\d+)+|\d+)(?!\d)", value)
    return tuple(int(part) for part in match.group(1).split(".")) if match else ()


def _version_at_least(actual: Sequence[int], minimum: Sequence[int]) -> bool:
    width = max(len(actual), len(minimum))
    left = tuple(actual) + (0,) * (width - len(actual))
    right = tuple(minimum) + (0,) * (width - len(minimum))
    return left >= right


def default_agent_config_path() -> Path:
    return Path(__file__).resolve().parents[2] / "config" / "agents.json"
