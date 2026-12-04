"""Human-controlled pilot maintenance and readiness application boundary."""

import uuid
from dataclasses import replace
from datetime import datetime, timezone

from virtuoso.storage.pilot_store import PilotStateStore

from .authorization import AuthorizationDenied, Capability, PrincipalType
from .pilot import (
    MaintenanceState,
    PilotCheckStatus,
    PilotReadinessReport,
    PilotReadinessStatus,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class PilotOperationsService:
    """Owns only local operations state; it does not repair or resume work."""

    CRITICAL_HEALTH_CHECKS = frozenset(
        {"storage_path", "store_readability", "quarantine", "unfinished_operations", "git_executable", "supervisor"}
    )

    def __init__(
        self,
        *,
        projects_root,
        authorization,
        runtime,
        health_service,
        maintenance_reader_group=None,
    ) -> None:
        self.store = PilotStateStore(
            projects_root, reader_group=maintenance_reader_group
        )
        self.authorization = authorization
        self.runtime = runtime
        self.health_service = health_service

    def maintenance(self, *, principal):
        self.authorization.require(principal, Capability.OBSERVABILITY_READ)
        return self.store.maintenance()

    def set_maintenance(self, enabled: bool, reason: str, *, principal) -> MaintenanceState:
        decision = self.authorization.require(principal, Capability.OPERATIONS_MAINTENANCE)
        if principal.principal_type != PrincipalType.OPERATOR:
            raise AuthorizationDenied(
                replace(decision, allowed=False, reason="maintenance_requires_human_operator")
            )
        event_id = f"event_{uuid.uuid4().hex}"
        record = MaintenanceState(
            1, bool(enabled), utc_now(), principal.principal_id, reason, event_id
        )
        with self.store.lock("maintenance"):
            self.store.write_maintenance(record)
            self.runtime.append_event(
                "pilot.maintenance.entered" if enabled else "pilot.maintenance.exited",
                owner_id=principal.principal_id,
                event_id=event_id,
                payload={"reason": reason[:500]},
            )
        return record

    def admission_allowed(self) -> bool:
        state = self.store.maintenance()
        return state is None or not state.enabled

    def readiness(
        self,
        *,
        principal,
        preflight=None,
        configuration=None,
        smoke_results=None,
    ) -> PilotReadinessReport:
        self.authorization.require(principal, Capability.OBSERVABILITY_READ)
        health = self.health_service.system_health(principal=principal)
        maintenance = self.store.maintenance()
        verification = self.store.latest_verification()
        warnings = []
        ready = True

        for check in health.checks:
            if check.name in self.CRITICAL_HEALTH_CHECKS and check.status != "pass":
                ready = False
            elif check.status != "pass":
                warnings.append(f"health:{check.name}:{check.status}")
        if maintenance is not None and maintenance.enabled:
            ready = False
            warnings.append("maintenance_enabled")
        if preflight is None:
            ready = False
            warnings.append("preflight_evidence_missing")
        elif preflight.status == PilotCheckStatus.FAIL:
            ready = False
        elif preflight.status == PilotCheckStatus.WARN:
            warnings.append("preflight_warnings")
        if configuration is None:
            ready = False
            warnings.append("configuration_evidence_missing")
        elif configuration.status == PilotCheckStatus.FAIL:
            ready = False
        elif configuration.status == PilotCheckStatus.WARN:
            warnings.append("configuration_warnings")
        if verification is None:
            warnings.append("verified_backup_missing")
        elif verification.restore_drill_at is None:
            warnings.append("restore_drill_missing")
        if smoke_results is None:
            warnings.append("pilot_smoke_evidence_missing")
        elif not bool(smoke_results.get("passed", False)):
            ready = False
        status = (
            PilotReadinessStatus.NOT_READY
            if not ready
            else PilotReadinessStatus.READY_WITH_WARNINGS
            if warnings
            else PilotReadinessStatus.READY
        )
        runtime_health = self.runtime.read_health()
        liveness = runtime_health.get("state") in {"active", "standby", "draining"}
        return PilotReadinessReport(
            1,
            utc_now(),
            status,
            liveness,
            ready,
            health.to_dict(),
            preflight.to_dict() if preflight else None,
            configuration.to_dict() if configuration else None,
            verification.to_dict() if verification else None,
            dict(smoke_results) if smoke_results else None,
            tuple(sorted(set(warnings))),
        )
