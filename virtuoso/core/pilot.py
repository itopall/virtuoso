"""Typed contracts for the single-host controlled pilot boundary."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any, Mapping, Optional, Tuple


SHA256_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def canonical_fingerprint(value: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _require_exact(raw: Mapping[str, Any], names: set[str], error: str) -> None:
    if not isinstance(raw, Mapping) or set(raw) != names:
        raise ValueError(error)


class PilotCheckStatus(str, Enum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"


@dataclass(frozen=True)
class PilotCheck:
    name: str
    status: PilotCheckStatus
    summary: str
    details: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not ID_PATTERN.fullmatch(self.name):
            raise ValueError("pilot_check_name_invalid")
        if not self.summary or len(self.summary) > 500:
            raise ValueError("pilot_check_summary_invalid")

    def to_dict(self) -> dict:
        value = asdict(self)
        value["status"] = self.status.value
        value["details"] = dict(self.details)
        return value


@dataclass(frozen=True)
class HostPreflightReport:
    schema_version: int
    generated_at: str
    status: PilotCheckStatus
    platform: str
    checks: Tuple[PilotCheck, ...]

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ValueError("pilot_preflight_schema_invalid")

    @classmethod
    def create(cls, generated_at: str, platform: str, checks) -> "HostPreflightReport":
        values = tuple(checks)
        status = (
            PilotCheckStatus.FAIL
            if any(item.status == PilotCheckStatus.FAIL for item in values)
            else PilotCheckStatus.WARN
            if any(item.status == PilotCheckStatus.WARN for item in values)
            else PilotCheckStatus.PASS
        )
        return cls(1, generated_at, status, platform, values)

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "status": self.status.value,
            "platform": self.platform,
            "checks": [item.to_dict() for item in self.checks],
        }


@dataclass(frozen=True)
class ConfigValidationReport:
    schema_version: int
    generated_at: str
    status: PilotCheckStatus
    checks: Tuple[PilotCheck, ...]

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ValueError("pilot_config_report_schema_invalid")

    @classmethod
    def create(cls, generated_at: str, checks) -> "ConfigValidationReport":
        report = HostPreflightReport.create(generated_at, "configuration", checks)
        return cls(1, generated_at, report.status, report.checks)

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "status": self.status.value,
            "checks": [item.to_dict() for item in self.checks],
        }


@dataclass(frozen=True)
class DeploymentIdentity:
    schema_version: int
    deployment_id: str
    application_version: str
    build_revision: str
    architecture_version: int
    installed_at: str

    def __post_init__(self) -> None:
        if self.schema_version != 1 or not ID_PATTERN.fullmatch(self.deployment_id):
            raise ValueError("deployment_identity_invalid")
        if self.architecture_version != 24:
            raise ValueError("deployment_architecture_version_invalid")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "DeploymentIdentity":
        names = {
            "schema_version", "deployment_id", "application_version",
            "build_revision", "architecture_version", "installed_at",
        }
        _require_exact(raw, names, "deployment_identity_schema_invalid")
        return cls(**raw)


@dataclass(frozen=True)
class MaintenanceState:
    schema_version: int
    enabled: bool
    changed_at: str
    changed_by: str
    reason: str
    event_id: str

    def __post_init__(self) -> None:
        if self.schema_version != 1 or type(self.enabled) is not bool:
            raise ValueError("maintenance_state_invalid")
        if not self.reason.strip() or len(self.reason) > 500:
            raise ValueError("maintenance_reason_invalid")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "MaintenanceState":
        names = {"schema_version", "enabled", "changed_at", "changed_by", "reason", "event_id"}
        _require_exact(raw, names, "maintenance_state_schema_invalid")
        return cls(**raw)


@dataclass(frozen=True)
class BackupManifest:
    schema_version: int
    backup_id: str
    created_at: str
    application_version: str
    build_revision: str
    deployment_id: str
    projects: Tuple[str, ...]
    repositories: Tuple[Mapping[str, Any], ...]
    ai_metadata: Tuple[Mapping[str, Any], ...]
    config_metadata: Tuple[Mapping[str, Any], ...]
    checksums: Mapping[str, str]
    warnings: Tuple[str, ...]
    manifest_fingerprint: str

    def __post_init__(self) -> None:
        if self.schema_version != 1 or not ID_PATTERN.fullmatch(self.backup_id):
            raise ValueError("backup_manifest_invalid")
        if tuple(sorted(set(self.projects))) != self.projects:
            raise ValueError("backup_projects_not_canonical")
        for path, digest in self.checksums.items():
            if not isinstance(path, str) or path.startswith("/") or ".." in path.split("/"):
                raise ValueError("backup_manifest_path_invalid")
            if not SHA256_PATTERN.fullmatch(digest):
                raise ValueError("backup_manifest_checksum_invalid")
        if not SHA256_PATTERN.fullmatch(self.manifest_fingerprint):
            raise ValueError("backup_manifest_fingerprint_invalid")
        expected = canonical_fingerprint(self._fingerprint_payload())
        if expected != self.manifest_fingerprint:
            raise ValueError("backup_manifest_fingerprint_mismatch")

    def _fingerprint_payload(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "backup_id": self.backup_id,
            "created_at": self.created_at,
            "application_version": self.application_version,
            "build_revision": self.build_revision,
            "deployment_id": self.deployment_id,
            "projects": list(self.projects),
            "repositories": [dict(item) for item in self.repositories],
            "ai_metadata": [dict(item) for item in self.ai_metadata],
            "config_metadata": [dict(item) for item in self.config_metadata],
            "checksums": dict(self.checksums),
            "warnings": list(self.warnings),
        }

    def to_dict(self) -> dict:
        return {**self._fingerprint_payload(), "manifest_fingerprint": self.manifest_fingerprint}

    @classmethod
    def create(cls, **values) -> "BackupManifest":
        payload = dict(values)
        payload["schema_version"] = 1
        payload["projects"] = tuple(sorted(set(payload["projects"])))
        for name in ("repositories", "ai_metadata", "config_metadata", "warnings"):
            payload[name] = tuple(payload.get(name, ()))
        payload["checksums"] = dict(sorted(payload.get("checksums", {}).items()))
        partial = cls.__new__(cls)
        for key, value in payload.items():
            object.__setattr__(partial, key, value)
        fingerprint = canonical_fingerprint(partial._fingerprint_payload())
        return cls(**payload, manifest_fingerprint=fingerprint)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "BackupManifest":
        names = {
            "schema_version", "backup_id", "created_at", "application_version",
            "build_revision", "deployment_id", "projects", "repositories",
            "ai_metadata", "config_metadata", "checksums", "warnings",
            "manifest_fingerprint",
        }
        _require_exact(raw, names, "backup_manifest_schema_invalid")
        values = dict(raw)
        for name in ("projects", "repositories", "ai_metadata", "config_metadata", "warnings"):
            if not isinstance(values[name], list):
                raise ValueError("backup_manifest_collection_invalid")
            values[name] = tuple(values[name])
        return cls(**values)


@dataclass(frozen=True)
class BackupVerificationRecord:
    schema_version: int
    backup_id: str
    verified_at: str
    restore_drill_at: Optional[str]
    result: str
    manifest_fingerprint: str
    event_id: str

    def __post_init__(self) -> None:
        if self.schema_version != 1 or self.result not in {"verified", "restore_verified", "failed"}:
            raise ValueError("backup_verification_record_invalid")
        if not SHA256_PATTERN.fullmatch(self.manifest_fingerprint):
            raise ValueError("backup_verification_fingerprint_invalid")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "BackupVerificationRecord":
        names = {"schema_version", "backup_id", "verified_at", "restore_drill_at", "result", "manifest_fingerprint", "event_id"}
        _require_exact(raw, names, "backup_verification_schema_invalid")
        return cls(**raw)


class PilotReadinessStatus(str, Enum):
    NOT_READY = "not_ready"
    READY_WITH_WARNINGS = "ready_with_warnings"
    READY = "ready"


@dataclass(frozen=True)
class PilotReadinessReport:
    schema_version: int
    generated_at: str
    status: PilotReadinessStatus
    liveness: bool
    readiness: bool
    health: Mapping[str, Any]
    preflight: Optional[Mapping[str, Any]]
    configuration: Optional[Mapping[str, Any]]
    backup_verification: Optional[Mapping[str, Any]]
    smoke_results: Optional[Mapping[str, Any]]
    warnings: Tuple[str, ...]

    def __post_init__(self) -> None:
        if self.schema_version != 1 or type(self.liveness) is not bool or type(self.readiness) is not bool:
            raise ValueError("pilot_readiness_report_invalid")
        if self.status == PilotReadinessStatus.READY and (not self.readiness or self.warnings):
            raise ValueError("pilot_readiness_status_inconsistent")

    def to_dict(self) -> dict:
        value = asdict(self)
        value["status"] = self.status.value
        value["warnings"] = list(self.warnings)
        return value
