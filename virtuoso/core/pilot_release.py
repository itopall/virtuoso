"""Typed contracts for controlled single-host pilot application releases."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Optional

from .pilot import ID_PATTERN, SHA256_PATTERN, _require_exact


REVISION_PATTERN = re.compile(r"^[0-9a-f]{40,64}$")


class PilotReleaseStatus(str, Enum):
    PREPARED = "prepared"
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    REJECTED = "rejected"


class ReleaseCompatibilityStatus(str, Enum):
    PENDING = "pending"
    PASS = "pass"
    FAIL = "fail"


class LegacyInstallEvidenceKind(str, Enum):
    MARKER_ERA = "marker-era"
    PRE_MARKER = "pre-marker"


@dataclass(frozen=True)
class PilotReleaseRecord:
    schema_version: int
    release_id: str
    revision: str
    prefix: str
    prepared_at: str
    prepared_by: str
    application_version: str
    architecture_version: int
    compatibility_status: ReleaseCompatibilityStatus
    compatibility_reason: str
    config_fingerprint: str
    previous_release_id: Optional[str]
    activated_at: Optional[str]
    status: PilotReleaseStatus

    def __post_init__(self) -> None:
        if self.schema_version != 1 or not ID_PATTERN.fullmatch(self.release_id):
            raise ValueError("pilot_release_identity_invalid")
        if not REVISION_PATTERN.fullmatch(self.revision):
            raise ValueError("pilot_release_revision_invalid")
        if self.release_id != f"release_{self.revision}":
            raise ValueError("pilot_release_id_revision_mismatch")
        path = Path(self.prefix)
        if not path.is_absolute() or path == Path("/") or ".." in path.parts:
            raise ValueError("pilot_release_prefix_invalid")
        if self.architecture_version != 24:
            raise ValueError("pilot_release_architecture_invalid")
        if not self.application_version or len(self.application_version) > 100:
            raise ValueError("pilot_release_application_version_invalid")
        if not SHA256_PATTERN.fullmatch(self.config_fingerprint):
            raise ValueError("pilot_release_config_fingerprint_invalid")
        if not self.compatibility_reason or len(self.compatibility_reason) > 500:
            raise ValueError("pilot_release_compatibility_reason_invalid")
        if self.previous_release_id is not None and not ID_PATTERN.fullmatch(
            self.previous_release_id
        ):
            raise ValueError("pilot_release_previous_invalid")
        if self.status == PilotReleaseStatus.ACTIVE and (
            self.compatibility_status != ReleaseCompatibilityStatus.PASS
            or not self.activated_at
        ):
            raise ValueError("pilot_release_active_state_invalid")

    def to_dict(self) -> dict:
        value = asdict(self)
        value["compatibility_status"] = self.compatibility_status.value
        value["status"] = self.status.value
        return value

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "PilotReleaseRecord":
        names = {
            "schema_version", "release_id", "revision", "prefix", "prepared_at",
            "prepared_by", "application_version", "architecture_version",
            "compatibility_status", "compatibility_reason", "config_fingerprint",
            "previous_release_id", "activated_at", "status",
        }
        _require_exact(raw, names, "pilot_release_record_schema_invalid")
        values = dict(raw)
        values["compatibility_status"] = ReleaseCompatibilityStatus(
            values["compatibility_status"]
        )
        values["status"] = PilotReleaseStatus(values["status"])
        return cls(**values)


@dataclass(frozen=True)
class PilotReleasePointer:
    schema_version: int
    active_release_id: str
    active_revision: str
    active_prefix: str
    previous_release_id: Optional[str]
    activated_at: str
    event_id: str

    def __post_init__(self) -> None:
        if self.schema_version != 1 or not ID_PATTERN.fullmatch(self.active_release_id):
            raise ValueError("pilot_release_pointer_invalid")
        if not REVISION_PATTERN.fullmatch(self.active_revision):
            raise ValueError("pilot_release_pointer_revision_invalid")
        if self.active_release_id != f"release_{self.active_revision}":
            raise ValueError("pilot_release_pointer_identity_mismatch")
        if not Path(self.active_prefix).is_absolute():
            raise ValueError("pilot_release_pointer_prefix_invalid")
        if self.previous_release_id is not None and not ID_PATTERN.fullmatch(
            self.previous_release_id
        ):
            raise ValueError("pilot_release_pointer_previous_invalid")
        if not ID_PATTERN.fullmatch(self.event_id):
            raise ValueError("pilot_release_pointer_event_invalid")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "PilotReleasePointer":
        names = {
            "schema_version", "active_release_id", "active_revision",
            "active_prefix", "previous_release_id", "activated_at", "event_id",
        }
        _require_exact(raw, names, "pilot_release_pointer_schema_invalid")
        return cls(**raw)


@dataclass(frozen=True)
class PilotReleaseOperation:
    schema_version: int
    operation_id: str
    operation_type: str
    release_id: str
    intent: Mapping[str, Any]
    started_at: str
    committed_at: Optional[str] = None
    status: str = "started"

    def __post_init__(self) -> None:
        if self.schema_version != 1 or not ID_PATTERN.fullmatch(self.operation_id):
            raise ValueError("pilot_release_operation_invalid")
        if self.operation_type not in {"release_activation", "release_adoption"}:
            raise ValueError("pilot_release_operation_type_invalid")
        if not ID_PATTERN.fullmatch(self.release_id):
            raise ValueError("pilot_release_operation_release_invalid")
        if self.status not in {"started", "committed"}:
            raise ValueError("pilot_release_operation_status_invalid")
        if (self.status == "committed") != bool(self.committed_at):
            raise ValueError("pilot_release_operation_commit_invalid")
        expected = {
            "release_id", "revision", "target_prefix", "previous_release_id",
            "previous_prefix", "rollback",
        }
        if not isinstance(self.intent, Mapping) or set(self.intent) != expected:
            raise ValueError("pilot_release_operation_intent_invalid")
        if (
            self.intent["release_id"] != self.release_id
            or not REVISION_PATTERN.fullmatch(str(self.intent["revision"]))
            or self.release_id != f"release_{self.intent['revision']}"
            or not Path(str(self.intent["target_prefix"])).is_absolute()
            or type(self.intent["rollback"]) is not bool
        ):
            raise ValueError("pilot_release_operation_intent_invalid")
        for name in ("previous_release_id", "previous_prefix"):
            value = self.intent[name]
            if value is not None and not isinstance(value, str):
                raise ValueError("pilot_release_operation_intent_invalid")

    def to_dict(self) -> dict:
        value = asdict(self)
        value["intent"] = dict(self.intent)
        return value

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "PilotReleaseOperation":
        names = {
            "schema_version", "operation_id", "operation_type", "release_id",
            "intent", "started_at", "committed_at", "status",
        }
        _require_exact(raw, names, "pilot_release_operation_schema_invalid")
        return cls(**raw)
