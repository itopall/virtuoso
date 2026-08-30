"""Pure controlled-pilot installation layout and template rendering helpers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional


class PilotInstallationError(ValueError):
    pass


def render_pilot_validation_configuration(
    template: str, *, service_python: Path
) -> str:
    try:
        payload = json.loads(template)
    except json.JSONDecodeError as error:
        raise PilotInstallationError(
            f"invalid pilot validation template: {error}"
        ) from error
    profiles = payload.get("profiles") if isinstance(payload, dict) else None
    default = profiles.get("default") if isinstance(profiles, dict) else None
    checks = default.get("checks") if isinstance(default, dict) else None
    if not isinstance(checks, list):
        raise PilotInstallationError(
            "pilot validation template must contain default checks"
        )
    matches = [
        check for check in checks
        if isinstance(check, dict)
        and check.get("name") == "python-unittest-discovery"
    ]
    if len(matches) != 1:
        raise PilotInstallationError(
            "pilot validation template must contain one Python discovery check"
        )
    check = matches[0]
    command = check.get("command")
    if command != [
        "@VIRTUOSO_SERVICE_PYTHON@", "-m", "unittest", "discover"
    ]:
        raise PilotInstallationError(
            "pilot Python validation command contract is invalid"
        )
    executable = Path(service_python)
    if not executable.is_absolute() or ".." in executable.parts:
        raise PilotInstallationError("pilot service Python path is invalid")
    command[0] = str(executable)
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


@dataclass(frozen=True)
class PilotInstallLayout:
    prefix: Path
    config_dir: Path
    projects_root: Path
    agent_runtime_root: Path
    current_pointer: Optional[Path] = None

    def __post_init__(self) -> None:
        pointer = Path(
            self.current_pointer
            or self.prefix.with_name(self.prefix.name + "-current")
        ).absolute()
        resolved = {
            "prefix": Path(self.prefix).resolve(),
            "config_dir": Path(self.config_dir).resolve(),
            "projects_root": Path(self.projects_root).resolve(),
            "agent_runtime_root": Path(self.agent_runtime_root).resolve(),
            "current_pointer": pointer,
        }
        for name, value in resolved.items():
            if not value.is_absolute() or value == Path("/"):
                raise PilotInstallationError(
                    f"{name} must be a non-root absolute path"
                )
            object.__setattr__(self, name, value)
        if len(set(resolved.values())) != len(resolved):
            raise PilotInstallationError("pilot installation roots must be distinct")
        roots = list(resolved.items())
        for left_name, left in roots:
            for right_name, right in roots:
                if left_name == right_name:
                    continue
                try:
                    right.relative_to(left)
                except ValueError:
                    continue
                raise PilotInstallationError(
                    f"{right_name} must not be nested inside {left_name}"
                )

    @property
    def app_root(self) -> Path:
        return self.prefix / "app"

    @property
    def active_app_root(self) -> Path:
        return self.current_pointer / "app"

    @property
    def venv_root(self) -> Path:
        return self.prefix / "venv"

    @property
    def worktree_root(self) -> Path:
        return self.projects_root / ".virtuoso" / "worktrees"

    @property
    def integration_root(self) -> Path:
        return self.projects_root / ".virtuoso" / "integration"

    @property
    def pilot_root(self) -> Path:
        return self.projects_root / ".virtuoso" / "pilot"

    @property
    def deployment_identity(self) -> Path:
        return self.pilot_root / "deployment.json"

    @property
    def active_authorization(self) -> Path:
        return self.config_dir / "authorization.pilot.json"

    @property
    def service_home(self) -> Path:
        return self.projects_root.parent / "service-home"

    def ownership_intent(self, service_user: str, service_group: str) -> Dict[str, dict]:
        return {
            str(self.prefix): {
                "owner": "root", "group": "root", "mode": "0755",
                "service_writable": False, "purpose": "immutable application and Python runtime",
            },
            str(self.venv_root): {
                "owner": "root", "group": service_group, "mode": "0750/0640",
                "service_writable": False, "purpose": "service-readable Python runtime; executable intent preserved",
            },
            str(self.config_dir): {
                "owner": "root", "group": service_group, "mode": "0750",
                "service_writable": False, "purpose": "privileged runtime-readable configuration",
            },
            str(self.config_dir / "virtuoso.env"): {
                "owner": "root", "group": service_group, "mode": "0640",
                "service_writable": False, "purpose": "active service environment",
            },
            str(self.projects_root): {
                "owner": service_user, "group": service_group, "mode": "0750",
                "service_writable": True, "purpose": "projects and mutable authoritative state",
            },
            str(self.service_home): {
                "owner": service_user, "group": service_group, "mode": "0700",
                "service_writable": True, "purpose": "service-local CLI state; excluded from pilot backup",
            },
            str(self.projects_root / ".virtuoso"): {
                "owner": service_user, "group": service_group, "mode": "0700",
                "service_writable": True, "purpose": "owner-private mutable runtime state",
            },
            str(self.worktree_root): {
                "owner": service_user, "group": service_group, "mode": "0700",
                "service_writable": True, "purpose": "owner-private task worktrees",
            },
            str(self.integration_root): {
                "owner": service_user, "group": service_group, "mode": "0700",
                "service_writable": True, "purpose": "owner-private integration workspaces",
            },
            str(self.pilot_root): {
                "owner": service_user, "group": service_group, "mode": "0750",
                "service_writable": True, "purpose": "service-group-readable pilot release metadata",
            },
            str(self.deployment_identity): {
                "owner": service_user, "group": service_group, "mode": "0600",
                "service_writable": True, "purpose": "private deployment identity",
            },
            str(self.agent_runtime_root): {
                "owner": "root", "group": "root", "mode": "0755",
                "service_writable": False, "purpose": "externally provisioned agent executables and runtimes",
            },
        }

    def render_environment(self, template: str) -> str:
        replacements = {
            "VIRTUOSO_REPOSITORY_ROOT": str(self.active_app_root),
            "VIRTUOSO_PROJECTS_ROOT": str(self.projects_root),
            "VIRTUOSO_AGENT_CONFIG": str(self.config_dir / "agents.json"),
            "VIRTUOSO_AUTHORIZATION_CONFIG": str(self.active_authorization),
            "VIRTUOSO_VALIDATION_CONFIG": str(self.config_dir / "validation.json"),
            "VIRTUOSO_RETENTION_CONFIG": str(self.config_dir / "retention.json"),
            "VIRTUOSO_ANALYZER_CONFIG": str(self.config_dir / "analyzers.json"),
            "VIRTUOSO_REVIEWER_CONFIG": str(self.config_dir / "reviewers.json"),
            "VIRTUOSO_PLANNER_CONFIG": str(self.config_dir / "planners.json"),
            "VIRTUOSO_WORKTREE_ROOT": str(self.worktree_root),
            "VIRTUOSO_INTEGRATION_ROOT": str(self.integration_root),
        }
        rendered = []
        found = set()
        for line in template.splitlines():
            key = line.split("=", 1)[0] if "=" in line else ""
            if key in replacements:
                rendered.append(f"{key}={replacements[key]}")
                found.add(key)
            else:
                rendered.append(line)
        missing = set(replacements) - found
        if missing:
            raise PilotInstallationError(
                f"pilot environment template missing keys: {', '.join(sorted(missing))}"
            )
        return "\n".join(rendered) + "\n"

    def render_agent_configuration(self, template: str) -> str:
        try:
            payload = json.loads(template)
        except json.JSONDecodeError as error:
            raise PilotInstallationError(f"invalid pilot agent template: {error}") from error
        old_root = "/opt/virtuoso-agent-runtime"
        new_root = str(self.agent_runtime_root)
        agents = payload.get("agents")
        if not isinstance(agents, dict) or not agents:
            raise PilotInstallationError("pilot agent template must contain agents")
        for values in agents.values():
            executable = values.get("executable")
            if isinstance(executable, str) and executable.startswith(old_root + "/"):
                values["executable"] = new_root + executable[len(old_root):]
            for requirement in values.get("runtime_requirements", []):
                runtime_executable = requirement.get("executable")
                if isinstance(runtime_executable, str) and runtime_executable.startswith(old_root + "/"):
                    requirement["executable"] = new_root + runtime_executable[len(old_root):]
        return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    def render_validation_configuration(self, template: str) -> str:
        return render_pilot_validation_configuration(
            template,
            service_python=self.current_pointer / "venv" / "bin" / "python",
        )
