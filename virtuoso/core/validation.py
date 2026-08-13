"""Config-driven workspace validation using the shared ProcessRunner."""

import json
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
    ValidationStatus,
    WorkspaceState,
)
from .workspaces import TaskWorkspaceManager


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ValidationConfigurationError(ValueError):
    pass


@dataclass(frozen=True)
class ValidationCheck:
    name: str
    command: List[str]
    timeout_seconds: float
    required: bool
    working_directory: str
    environment: Mapping[str, str]


class ValidationProfile:
    def __init__(self, name: str, checks: List[ValidationCheck], source_path: Optional[Path] = None) -> None:
        self.name = name
        self.checks = checks
        self.source_path = Path(source_path).resolve() if source_path else None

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
        return cls(profile, checks, Path(path))


class ValidationPipeline:
    def __init__(
        self,
        profile: ValidationProfile,
        workspace_manager: TaskWorkspaceManager,
        process_runner: Optional[ProcessRunner] = None,
    ) -> None:
        self.profile = profile
        self.workspace_manager = workspace_manager
        self.process_runner = process_runner or ProcessRunner()

    def run(self, project, workspace: WorkspaceState) -> ValidationResult:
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
        )
        store = ValidationStore(project)
        store.create(record)
        required_failed = False
        errors = False
        for check in self.profile.checks:
            result = self.process_runner.run(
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
