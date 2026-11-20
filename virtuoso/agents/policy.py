"""Semantic compatibility between release and operator agent policies."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Tuple

from .registry import (
    AgentConfigError,
    AgentDefinition,
    AgentRegistry,
    default_agent_config_path,
)


@dataclass(frozen=True)
class AgentPolicyIssue:
    code: str
    agent: Optional[str]
    field: str
    release_value: Any
    runtime_value: Any

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "agent": self.agent,
            "field": self.field,
            "release_value": self.release_value,
            "runtime_value": self.runtime_value,
        }


@dataclass(frozen=True)
class AgentPolicyCompatibility:
    release_policy_path: str
    runtime_policy_path: str
    compatible: bool
    release_default_agent: Optional[str]
    runtime_default_agent: Optional[str]
    agents: Tuple[Mapping[str, Any], ...]
    issues: Tuple[AgentPolicyIssue, ...]

    def to_dict(self) -> dict:
        return {
            "compatible": self.compatible,
            "release_policy_path": self.release_policy_path,
            "runtime_policy_path": self.runtime_policy_path,
            "release_default_agent": self.release_default_agent,
            "runtime_default_agent": self.runtime_default_agent,
            "agent_count": len(self.agents),
            "agents": [dict(item) for item in self.agents[:50]],
            "issue_count": len(self.issues),
            "issues": [item.to_dict() for item in self.issues[:50]],
        }


class AgentPolicyCompatibilityError(AgentConfigError):
    def __init__(self, report: AgentPolicyCompatibility) -> None:
        self.report = report
        codes = ",".join(item.code for item in report.issues[:5])
        super().__init__(f"runtime_agent_policy_incompatible:{codes or 'unknown'}")


@dataclass(frozen=True)
class AgentPolicyMigrationPlan:
    required: bool
    auto_proposable: bool
    compatibility: AgentPolicyCompatibility
    proposed_policy: Optional[Mapping[str, Any]]
    changes: Tuple[Mapping[str, Any], ...]
    blockers: Tuple[str, ...]
    proposed_fingerprint: Optional[str]

    def to_dict(self) -> dict:
        return {
            "required": self.required,
            "auto_proposable": self.auto_proposable,
            "compatibility": self.compatibility.to_dict(),
            "changes": [dict(item) for item in self.changes],
            "blockers": list(self.blockers),
            "proposed_fingerprint": self.proposed_fingerprint,
        }


def release_agent_policy_path() -> Path:
    """Return the immutable pilot policy shipped beside the running code."""
    return Path(__file__).resolve().parents[2] / "config" / "agents.pilot.example.json"


def resolve_release_agent_policy_path(baseline: str = "pilot") -> Path:
    """Return the immutable release agent policy path for a named baseline."""
    if baseline == "pilot":
        return release_agent_policy_path()
    if baseline == "desktop":
        return default_agent_config_path()
    raise ValueError(f"Unsupported agent policy baseline: {baseline!r}")


def inspect_agent_policy_compatibility(
    runtime_policy_path: Path,
    *,
    release_policy_path: Optional[Path] = None,
) -> tuple[AgentPolicyCompatibility, Optional[AgentRegistry]]:
    """Load and compare policy without mutating either authority."""
    requested_runtime = Path(runtime_policy_path).absolute()
    requested_release = Path(
        release_policy_path or release_agent_policy_path()
    ).absolute()
    runtime_path = requested_runtime.resolve()
    release_path = requested_release.resolve()
    issues = []
    if requested_release.is_symlink():
        issues.append(AgentPolicyIssue(
            "release_policy_invalid", None, "policy",
            "non-symlink release-owned agent policy", str(requested_release),
        ))
        return _report(release_path, runtime_path, None, None, (), issues), None
    if requested_runtime.is_symlink():
        issues.append(AgentPolicyIssue(
            "runtime_policy_invalid", None, "policy",
            "non-symlink operator-owned agent policy", str(requested_runtime),
        ))
        return _report(release_path, runtime_path, None, None, (), issues), None
    try:
        release_registry = AgentRegistry.from_file(release_path)
    except (OSError, ValueError) as error:
        issues.append(AgentPolicyIssue(
            "release_policy_invalid", None, "policy",
            "valid release-owned agent policy", str(error)[:300],
        ))
        return _report(release_path, runtime_path, None, None, (), issues), None
    try:
        runtime_registry = AgentRegistry.from_file(runtime_path)
    except (OSError, ValueError) as error:
        issues.append(AgentPolicyIssue(
            "runtime_policy_invalid", None, "policy",
            "valid operator-owned agent policy", str(error)[:300],
        ))
        return _report(
            release_path, runtime_path, release_registry, None, (), issues
        ), None

    return inspect_agent_policy_registries(
        release_registry,
        runtime_registry,
        release_policy_path=str(release_path),
        runtime_policy_path=str(runtime_path),
    )


def inspect_agent_policy_registries(
    release_registry: AgentRegistry,
    runtime_registry: AgentRegistry,
    *,
    release_policy_path: str,
    runtime_policy_path: str,
) -> tuple[AgentPolicyCompatibility, AgentRegistry]:
    """Compare validated registries without depending on filesystem staging."""
    issues = []
    release = {
        item.key: item
        for item in release_registry.definitions(enabled_only=False)
    }
    runtime = {
        item.key: item
        for item in runtime_registry.definitions(enabled_only=False)
    }
    agent_details = []
    for key in sorted(set(release) | set(runtime)):
        baseline = release.get(key)
        active = runtime.get(key)
        agent_details.append(_agent_details(key, baseline, active))
        if baseline is None:
            if active is not None and (
                active.enabled or active.capabilities or active.fallback
            ):
                issues.append(AgentPolicyIssue(
                    "agent_not_permitted", key, "agent", None,
                    _agent_policy_value(active),
                ))
            continue
        if active is None:
            continue
        _compare_agent(baseline, active, issues)

    runtime_default = runtime.get(runtime_registry.default_agent)
    release_default_target = release.get(runtime_registry.default_agent)
    if (
        runtime_default is None
        or not runtime_default.enabled
        or release_default_target is None
        or not release_default_target.enabled
    ):
        issues.append(AgentPolicyIssue(
            "default_agent_not_permitted", None, "default_agent",
            sorted(key for key, item in release.items() if item.enabled),
            runtime_registry.default_agent,
        ))
    return _report(
        Path(release_policy_path),
        Path(runtime_policy_path),
        release_registry,
        runtime_registry,
        tuple(agent_details),
        issues,
    ), runtime_registry


def inspect_agent_policy_mappings(
    runtime_policy: Mapping[str, Any],
    release_policy: Mapping[str, Any],
    *,
    runtime_policy_path: str = "runtime:agents.json",
    release_policy_path: str = "release:agents.pilot.example.json",
) -> tuple[AgentPolicyCompatibility, Optional[AgentRegistry]]:
    """Validate and compare decoded policy documents without writing temp files."""
    try:
        release_registry = AgentRegistry.from_mapping(copy.deepcopy(dict(release_policy)))
    except (TypeError, ValueError) as error:
        issue = AgentPolicyIssue(
            "release_policy_invalid", None, "policy",
            "valid release-owned agent policy", str(error)[:300],
        )
        return _report(
            Path(release_policy_path), Path(runtime_policy_path), None, None, (), (issue,)
        ), None
    try:
        runtime_registry = AgentRegistry.from_mapping(copy.deepcopy(dict(runtime_policy)))
    except (TypeError, ValueError) as error:
        issue = AgentPolicyIssue(
            "runtime_policy_invalid", None, "policy",
            "valid operator-owned agent policy", str(error)[:300],
        )
        return _report(
            Path(release_policy_path), Path(runtime_policy_path),
            release_registry, None, (), (issue,),
        ), None
    return inspect_agent_policy_registries(
        release_registry,
        runtime_registry,
        release_policy_path=release_policy_path,
        runtime_policy_path=runtime_policy_path,
    )


def plan_safe_agent_policy_narrowing(
    runtime_policy: Mapping[str, Any],
    release_policy: Mapping[str, Any],
    *,
    runtime_policy_path: str = "runtime:agents.json",
    release_policy_path: str = "release:agents.pilot.example.json",
) -> AgentPolicyMigrationPlan:
    """Propose only removal of authority from a valid runtime agent policy."""
    compatibility, _ = inspect_agent_policy_mappings(
        runtime_policy,
        release_policy,
        runtime_policy_path=runtime_policy_path,
        release_policy_path=release_policy_path,
    )
    if compatibility.compatible:
        return AgentPolicyMigrationPlan(
            False, True, compatibility, None, (), (), None
        )
    safely_narrowable = {
        "agent_enabled_expansion",
        "capability_expansion",
        "fallback_expansion",
        "fallback_trigger_expansion",
        "agent_not_permitted",
    }
    blockers = tuple(sorted({
        item.code for item in compatibility.issues
        if item.code not in safely_narrowable
    }))
    if blockers:
        return AgentPolicyMigrationPlan(
            True, False, compatibility, None, (), blockers, None
        )

    proposed = copy.deepcopy(dict(runtime_policy))
    proposed_agents = proposed.get("agents")
    release_agents = release_policy.get("agents")
    if not isinstance(proposed_agents, dict) or not isinstance(release_agents, Mapping):
        return AgentPolicyMigrationPlan(
            True, False, compatibility, None, (), ("policy_shape_ambiguous",), None
        )
    changes = []
    for key in sorted(proposed_agents):
        active = proposed_agents[key]
        baseline = release_agents.get(key)
        if not isinstance(active, dict):
            return AgentPolicyMigrationPlan(
                True, False, compatibility, None, (), ("policy_shape_ambiguous",), None
            )
        if not isinstance(baseline, Mapping):
            for field, narrowed in (
                ("enabled", False), ("capabilities", []),
                ("fallback", []), ("fallback_on", []),
            ):
                before = active.get(field, [] if field != "enabled" else True)
                if before != narrowed:
                    changes.append(_migration_change(key, field, before, narrowed))
                    active[field] = narrowed
            continue
        if bool(active.get("enabled", True)) and not bool(baseline.get("enabled", True)):
            changes.append(_migration_change(key, "enabled", True, False))
            active["enabled"] = False
        for field in ("capabilities", "fallback", "fallback_on"):
            before = active.get(field, [])
            allowed = baseline.get(field, [])
            if not isinstance(before, list) or not isinstance(allowed, list):
                return AgentPolicyMigrationPlan(
                    True, False, compatibility, None, (), ("policy_shape_ambiguous",), None
                )
            allowed_set = set(allowed)
            seen = set()
            narrowed = []
            for value in before:
                if value in allowed_set and value not in seen:
                    narrowed.append(value)
                    seen.add(value)
            if narrowed != before:
                changes.append(_migration_change(key, field, before, narrowed))
                active[field] = narrowed

    proposed_report, _ = inspect_agent_policy_mappings(
        proposed,
        release_policy,
        runtime_policy_path=runtime_policy_path,
        release_policy_path=release_policy_path,
    )
    if not proposed_report.compatible:
        remaining = tuple(sorted({item.code for item in proposed_report.issues}))
        return AgentPolicyMigrationPlan(
            True, False, compatibility, None, tuple(changes), remaining, None
        )
    encoded = json.dumps(
        proposed, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return AgentPolicyMigrationPlan(
        True,
        True,
        compatibility,
        proposed,
        tuple(changes),
        (),
        "sha256:" + hashlib.sha256(encoded).hexdigest(),
    )


def _migration_change(agent: str, field: str, before: Any, after: Any) -> dict:
    return {
        "agent": agent,
        "field": field,
        "before": before,
        "after": after,
        "direction": "narrow",
    }


def load_compatible_agent_registry(
    runtime_policy_path: Path,
    *,
    release_policy_path: Optional[Path] = None,
) -> AgentRegistry:
    """Load the exact runtime registry only when within the release upper bound."""
    report, registry = inspect_agent_policy_compatibility(
        runtime_policy_path, release_policy_path=release_policy_path
    )
    if not report.compatible or registry is None:
        raise AgentPolicyCompatibilityError(report)
    return registry


def _report(
    release_path: Path,
    runtime_path: Path,
    release_registry: Optional[AgentRegistry],
    runtime_registry: Optional[AgentRegistry],
    agents,
    issues,
) -> AgentPolicyCompatibility:
    return AgentPolicyCompatibility(
        str(release_path),
        str(runtime_path),
        not issues,
        release_registry.default_agent if release_registry else None,
        runtime_registry.default_agent if runtime_registry else None,
        tuple(agents),
        tuple(issues),
    )


def _compare_agent(
    release: AgentDefinition,
    runtime: AgentDefinition,
    issues: list[AgentPolicyIssue],
) -> None:
    if runtime.enabled and not release.enabled:
        issues.append(AgentPolicyIssue(
            "agent_enabled_expansion", runtime.key, "enabled",
            release.enabled, runtime.enabled,
        ))
    release_capabilities = {item.value for item in release.capabilities}
    runtime_capabilities = {item.value for item in runtime.capabilities}
    extra_capabilities = sorted(runtime_capabilities - release_capabilities)
    if extra_capabilities:
        issues.append(AgentPolicyIssue(
            "capability_expansion", runtime.key, "capabilities",
            sorted(release_capabilities), sorted(runtime_capabilities),
        ))
    if not _is_subsequence(runtime.fallback, release.fallback):
        issues.append(AgentPolicyIssue(
            "fallback_expansion", runtime.key, "fallback",
            list(release.fallback[:50]), list(runtime.fallback[:50]),
        ))
    if (
        len(runtime.fallback_on) != len(set(runtime.fallback_on))
        or not set(runtime.fallback_on).issubset(release.fallback_on)
    ):
        issues.append(AgentPolicyIssue(
            "fallback_trigger_expansion", runtime.key, "fallback_on",
            list(release.fallback_on[:50]), list(runtime.fallback_on[:50]),
        ))
    if runtime.adapter_path != release.adapter_path:
        issues.append(AgentPolicyIssue(
            "adapter_contract_changed", runtime.key, "adapter",
            release.adapter_path, runtime.adapter_path,
        ))
    if runtime.provisioning_mode != release.provisioning_mode:
        issues.append(AgentPolicyIssue(
            "provisioning_contract_changed", runtime.key, "provisioning_mode",
            release.provisioning_mode, runtime.provisioning_mode,
        ))
    _compare_executable(
        runtime.key, "executable", release.executable, runtime.executable, issues
    )
    release_requirements = {item.name: item for item in release.runtime_requirements}
    runtime_requirements = {item.name: item for item in runtime.runtime_requirements}
    for name, expected in release_requirements.items():
        actual = runtime_requirements.get(name)
        field = f"runtime_requirements.{name}"
        if actual is None:
            issues.append(AgentPolicyIssue(
                "runtime_requirement_removed", runtime.key, field,
                expected.name, None,
            ))
            continue
        _compare_executable(
            runtime.key,
            f"{field}.executable",
            expected.executable,
            actual.executable,
            issues,
        )
        if actual.version_arguments != expected.version_arguments:
            issues.append(AgentPolicyIssue(
                "runtime_probe_contract_changed",
                runtime.key,
                f"{field}.version_arguments",
                list(expected.version_arguments),
                list(actual.version_arguments),
            ))
        if not _minimum_at_least(actual.minimum_version, expected.minimum_version):
            issues.append(AgentPolicyIssue(
                "runtime_minimum_weakened",
                runtime.key,
                f"{field}.minimum_version",
                expected.minimum_version,
                actual.minimum_version,
            ))


def _compare_executable(
    agent: str,
    field: str,
    release_value: str,
    runtime_value: str,
    issues: list[AgentPolicyIssue],
) -> None:
    expected = Path(release_value)
    actual = Path(runtime_value)
    contract_matches = (
        actual.is_absolute() and actual.name == expected.name
        if expected.is_absolute()
        else runtime_value == release_value
    )
    if not contract_matches:
        issues.append(AgentPolicyIssue(
            "executable_contract_changed",
            agent,
            field,
            {"absolute": expected.is_absolute(), "name": expected.name},
            {"absolute": actual.is_absolute(), "name": actual.name},
        ))


def _is_subsequence(actual: Sequence[str], expected: Sequence[str]) -> bool:
    if len(actual) != len(set(actual)):
        return False
    position = 0
    for value in actual:
        try:
            position = expected.index(value, position) + 1
        except ValueError:
            return False
    return True


def _minimum_at_least(actual: Optional[str], expected: Optional[str]) -> bool:
    if expected is None:
        return True
    if actual is None:
        return False
    left = _version(actual)
    right = _version(expected)
    if not left or not right:
        return actual == expected
    width = max(len(left), len(right))
    return left + (0,) * (width - len(left)) >= right + (0,) * (width - len(right))


def _version(value: str) -> tuple[int, ...]:
    match = re.search(r"(?<!\d)(\d+(?:\.\d+)*)(?!\d)", value)
    return tuple(int(item) for item in match.group(1).split(".")) if match else ()


def _agent_policy_value(definition: AgentDefinition) -> dict:
    return {
        "enabled": definition.enabled,
        "capabilities": [item.value for item in definition.capabilities],
        "fallback": list(definition.fallback[:50]),
        "fallback_on": list(definition.fallback_on[:50]),
    }


def _agent_details(
    key: str,
    release: Optional[AgentDefinition],
    runtime: Optional[AgentDefinition],
) -> dict:
    return {
        "key": key,
        "release_present": release is not None,
        "release_enabled": release.enabled if release else None,
        "release_capabilities": (
            [item.value for item in release.capabilities] if release else []
        ),
        "release_fallback": list(release.fallback[:50]) if release else [],
        "release_fallback_on": list(release.fallback_on[:50]) if release else [],
        "runtime_present": runtime is not None,
        "runtime_enabled": runtime.enabled if runtime else None,
        "runtime_capabilities": (
            [item.value for item in runtime.capabilities] if runtime else []
        ),
        "runtime_fallback": list(runtime.fallback[:50]) if runtime else [],
        "runtime_fallback_on": list(runtime.fallback_on[:50]) if runtime else [],
    }
