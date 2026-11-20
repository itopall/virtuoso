"""Config-driven workspace validation using the shared ProcessRunner."""

import hashlib
import json
import os
import re
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Mapping, Optional

from virtuoso.process import ProcessRunner
from virtuoso.storage.validation_store import ValidationStore

from .models import (
    ValidationCheckResult,
    ValidationResult,
    ValidationRequirement,
    ValidationStatus,
    WorkspaceState,
    normalize_box_evidence,
)
from .workspaces import TaskWorkspaceManager


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ValidationConfigurationError(ValueError):
    pass


SERVICE_PYTHON_PLACEHOLDER = "@VIRTUOSO_SERVICE_PYTHON@"
_COMMAND_PLACEHOLDER = re.compile(r"@[A-Za-z_][A-Za-z0-9_]*@")


def _resolve_validation_command(name: str, command: List[str]) -> List[str]:
    placeholders = [
        (index, match.group(0))
        for index, argument in enumerate(command)
        for match in _COMMAND_PLACEHOLDER.finditer(argument)
    ]
    if not placeholders:
        return list(command)
    if placeholders != [(0, SERVICE_PYTHON_PLACEHOLDER)] or (
        command[0] != SERVICE_PYTHON_PLACEHOLDER
    ):
        raise ValidationConfigurationError(
            f"Check {name} command contains an unsupported placeholder"
        )
    executable = Path(sys.executable)
    if (
        not executable.is_absolute()
        or not executable.is_file()
        or not os.access(executable, os.X_OK)
    ):
        raise ValidationConfigurationError(
            f"Check {name} cannot resolve the controlled service Python"
        )
    # Canonicalize only the parent directory (e.g. current -> releases/<commit>)
    # without following the bin/python file symlink, so PEP 405 pyvenv.cfg
    # discovery and venv site-packages semantics remain intact inside the box.
    canonical = Path(os.path.realpath(executable.parent)) / executable.name
    return [str(canonical), *command[1:]]


@dataclass(frozen=True)
class ValidationCheck:
    name: str
    command: List[str]
    timeout_seconds: float
    required: bool
    working_directory: str
    environment: Mapping[str, str]


class ValidationProfile:
    def __init__(
        self,
        name: str,
        checks: List[ValidationCheck],
        source_path: Optional[Path] = None,
        *,
        allow_no_checks: bool = False,
    ) -> None:
        self.name = name
        self.checks = [
            ValidationCheck(
                check.name,
                _resolve_validation_command(check.name, check.command),
                check.timeout_seconds,
                check.required,
                check.working_directory,
                check.environment,
            )
            for check in checks
        ]
        self.source_path = Path(source_path).resolve() if source_path else None
        self.allow_no_checks = allow_no_checks

    @property
    def fingerprint(self) -> str:
        payload={
            "name":self.name,
            "allow_no_checks":self.allow_no_checks,
            "checks":[{
                "name":item.name,"command":list(item.command),
                "timeout_seconds":item.timeout_seconds,"required":item.required,
                "working_directory":item.working_directory,
                "environment":dict(sorted(item.environment.items())),
            } for item in self.checks],
        }
        raw=json.dumps(payload,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode("utf-8")
        return "sha256:"+hashlib.sha256(raw).hexdigest()

    def test_generation_guidance(self) -> Optional[str]:
        required = [check for check in self.checks if check.required]
        if not required:
            return None
        check_names = [check.name for check in required]
        guidance = [
            "Generated tests must be compatible with the active "
            "operator-controlled validation profile.",
            f"Validation profile: {json.dumps(self.name, ensure_ascii=False)}.",
            "Required validation checks (names are configuration data): "
            f"{json.dumps(check_names, ensure_ascii=False)}.",
            "Do not assume test frameworks or dependencies that are not "
            "implied by these configured checks.",
        ]
        if any(
            check.command[1:4] == ["-m", "unittest", "discover"]
            for check in required
        ):
            guidance.extend([
                "The configured Python runner uses standard-library unittest "
                "discovery (`python -m unittest discover`).",
                "Write unittest-compatible, discoverable tests. Do not import "
                "or require pytest or another undeclared third-party test framework.",
            ])
        return "\n".join(guidance)

    @classmethod
    def from_file(cls, path: Path, profile: str = "default") -> "ValidationProfile":
        try:
            with Path(path).open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError) as error:
            raise ValidationConfigurationError(
                f"Cannot read validation config {path}: {error}"
            ) from error
        profiles = payload.get("profiles") if isinstance(payload, dict) else None
        selected = profiles.get(profile) if isinstance(profiles, dict) else None
        if not isinstance(selected, dict) or not isinstance(selected.get("checks"), list):
            raise ValidationConfigurationError(
                f"Validation profile {profile!r} is missing or invalid"
            )
        allow_no_checks = selected.get("allow_no_checks", False)
        if not isinstance(allow_no_checks, bool):
            raise ValidationConfigurationError(
                f"Validation profile {profile!r} allow_no_checks must be boolean"
            )
        checks = []
        seen = set()
        for raw in selected["checks"]:
            if not isinstance(raw, dict):
                raise ValidationConfigurationError("Validation check must be an object")
            name = raw.get("name")
            command = raw.get("command")
            timeout = raw.get("timeout_seconds")
            required = raw.get("required")
            working = raw.get("working_directory")
            environment = raw.get("env", {})
            if not isinstance(name, str) or not name or name in seen:
                raise ValidationConfigurationError("Validation check name is invalid/duplicate")
            if not isinstance(command, list) or not command or not all(
                isinstance(item, str) and item for item in command
            ):
                raise ValidationConfigurationError(f"Check {name} command must be argv")
            if not isinstance(timeout, (int, float)) or timeout <= 0:
                raise ValidationConfigurationError(f"Check {name} timeout must be positive")
            if not isinstance(required, bool):
                raise ValidationConfigurationError(f"Check {name} required must be boolean")
            if working not in {"task_workspace", "integration_workspace"}:
                raise ValidationConfigurationError(
                    f"Check {name} working directory is invalid"
                )
            if not isinstance(environment, dict) or not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in environment.items()
            ):
                raise ValidationConfigurationError(f"Check {name} env must be strings")
            seen.add(name)
            checks.append(
                ValidationCheck(name, list(command), float(timeout), required, working, environment)
            )
        return cls(
            profile,
            checks,
            Path(path),
            allow_no_checks=allow_no_checks,
        )


class ValidationPipeline:
    def __init__(
        self,
        profile: ValidationProfile,
        workspace_manager: TaskWorkspaceManager,
        process_runner: Optional[ProcessRunner] = None,
        check_runner: Optional[ProcessRunner] = None,
    ) -> None:
        self.profile = profile
        self.workspace_manager = workspace_manager
        # Virtuoso's own git runs through process_runner; the configured
        # check commands (code an agent wrote may run in them) through
        # check_runner, the agent box runner when the coordination service
        # sets one.
        self.process_runner = process_runner or ProcessRunner()
        self.check_runner = check_runner

    def run(
        self,
        project,
        workspace: WorkspaceState,
        *,
        requirement: ValidationRequirement = ValidationRequirement.REQUIRED,
    ) -> ValidationResult:
        self.workspace_manager.validate_workspace(project, workspace)
        path = self.workspace_manager.workspace_path(workspace)
        return self._run_at(
            project,
            task_id=workspace.task_id,
            workspace_id=workspace.workspace_id,
            path=path,
            fingerprint=lambda: self.workspace_manager.fingerprint_workspace(
                project, workspace
            ),
            requirement=requirement,
        )

    def run_integration(
        self,
        project,
        *,
        task_id: str,
        publish_id: str,
        workspace_id: str,
        path: Path,
        fingerprint: Callable[[], str],
        purpose: str = "integration",
        requirement: ValidationRequirement = ValidationRequirement.REQUIRED,
    ) -> ValidationResult:
        """Reuse the configured commands with an explicit integration cwd."""
        return self._run_at(
            project,
            task_id=task_id,
            workspace_id=workspace_id,
            path=Path(path).resolve(),
            fingerprint=fingerprint,
            purpose=purpose,
            publish_id=publish_id,
            requirement=requirement,
        )

    def _run_at(
        self,
        project,
        *,
        task_id: str,
        workspace_id: str,
        path: Path,
        fingerprint: Callable[[], str],
        purpose: str = "task",
        publish_id: Optional[str] = None,
        requirement: ValidationRequirement = ValidationRequirement.REQUIRED,
    ) -> ValidationResult:
        record = ValidationResult(
            schema_version=1,
            validation_id=f"validation_{uuid.uuid4().hex}",
            task_id=task_id,
            workspace_id=workspace_id,
            status=ValidationStatus.RUNNING,
            checks=[],
            started_at=_utc_now(),
            purpose=purpose,
            publish_id=publish_id,
            requirement=requirement,
        )
        store = ValidationStore(project)
        store.create(record)
        if requirement == ValidationRequirement.NOT_REQUIRED or (
            not self.profile.checks and self.profile.allow_no_checks
        ):
            record.requirement = ValidationRequirement.NOT_REQUIRED
            record.workspace_fingerprint = fingerprint()
            record.completed_at = _utc_now()
            record.status = ValidationStatus.NOT_REQUIRED
            record.summary = (
                "validation not required by configured policy; 0 checks ran"
            )
            return store.update(record)
        if not self.profile.checks:
            record.workspace_fingerprint = fingerprint()
            record.completed_at = _utc_now()
            record.status = ValidationStatus.NOT_CONFIGURED
            record.summary = (
                "validation required but no executable checks are configured"
            )
            return store.update(record)
        required_failed = False
        errors = False
        for check in self.profile.checks:
            result = (self.check_runner or self.process_runner).run(
                check.command,
                actor=f"validation:{check.name}",
                cwd=path,
                timeout_seconds=check.timeout_seconds,
                environment=dict(check.environment),
            )
            status = "passed" if result.success else (
                "error" if result.exit_code is None else "failed"
            )
            message = (result.stderr or result.stdout or status).strip().replace("\x00", "")
            record.checks.append(
                ValidationCheckResult(
                    check.name,
                    status,
                    result.exit_code,
                    result.duration_seconds,
                    message[:1000],
                    check.required,
                    box_evidence=normalize_box_evidence(result.box_evidence),
                )
            )
            if check.required and not result.success:
                required_failed = True
            if status == "error":
                errors = True
        record.workspace_fingerprint = fingerprint()
        record.completed_at = _utc_now()
        record.status = (
            ValidationStatus.ERROR if errors and required_failed else
            ValidationStatus.FAILED if required_failed else
            ValidationStatus.PASSED
        )
        warnings = sum(
            1 for item in record.checks if not item.required and item.status != "passed"
        )
        record.summary = (
            f"{len(record.checks)} checks; "
            f"{sum(item.status == 'passed' for item in record.checks)} passed; "
            f"{warnings} optional warnings"
        )
        return store.update(record)
