"""Transactional operator orchestration for a controlled pilot deployment."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional

from virtuoso.agents.policy import (
    inspect_agent_policy_mappings,
    plan_safe_agent_policy_narrowing,
)
from virtuoso.core.authorization import Principal
from virtuoso.core.pilot import PilotCheckStatus
from virtuoso.core.pilot_service import PilotOperationsService
from virtuoso.core.pilot_release import PilotReleaseStatus
from virtuoso.core.redaction import ConservativeContextRedactor
from virtuoso.pilot_operations import application_identity
from virtuoso.release_operations import PilotReleaseError, PilotReleaseManager, run_command
from virtuoso.storage.filesystem import atomic_copy_file, sync_directory
from virtuoso.storage.pilot_deployment_store import PilotDeploymentStore
from virtuoso.storage.pilot_store import PilotStateStore
from virtuoso.storage.runtime import RuntimeStore


EXACT_REVISION = re.compile(r"^[0-9a-f]{40}$")
SERVICE_UNIT = "virtuoso.service"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class PilotDeploymentError(RuntimeError):
    pass


class SystemdServiceController:
    """Fixed-unit service control; no caller-supplied systemctl operation exists."""

    def __init__(self, *, command_runner: Callable = run_command, unit: str = SERVICE_UNIT):
        if unit != SERVICE_UNIT:
            raise PilotDeploymentError("pilot_deployment_service_unit_invalid")
        self.command_runner = command_runner
        self.unit = unit

    def state(self) -> str:
        result = self.command_runner(
            ("systemctl", "is-active", self.unit), check=False
        )
        value = (result.stdout or result.stderr or "unknown").strip().lower()
        return value.splitlines()[0] if value else "unknown"

    def stop(self) -> None:
        self.command_runner(("systemctl", "stop", self.unit))
        if self.state() not in {"inactive", "failed"}:
            raise PilotDeploymentError("pilot_deployment_service_stop_unconfirmed")

    def start(self) -> None:
        self.command_runner(("systemctl", "start", self.unit))
        if self.state() != "active":
            raise PilotDeploymentError("pilot_deployment_service_start_unconfirmed")


class DeploymentMaintenanceController:
    """Reuse the authorized maintenance application boundary without agent startup."""

    def __init__(
        self, *, projects_root: Path, authorization, reader_group=None
    ) -> None:
        self.service = PilotOperationsService(
            projects_root=projects_root,
            authorization=authorization,
            runtime=RuntimeStore(projects_root),
            health_service=None,
            maintenance_reader_group=reader_group,
        )

    def state(self, *, principal: Principal):
        return self.service.maintenance(principal=principal)

    def enter(self, reason: str, *, principal: Principal):
        return self.service.set_maintenance(True, reason, principal=principal)

    def exit(self, reason: str, *, principal: Principal):
        return self.service.set_maintenance(False, reason, principal=principal)


class AgentConfigMigrator:
    """Back up and atomically install an already-proven narrowing policy."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = Path(config_path).absolute()
        if ".." in self.config_path.parts or self.config_path == Path("/"):
            raise PilotDeploymentError("config_migration_path_invalid")

    def apply(
        self,
        *,
        proposed_policy: Mapping[str, object],
        release_policy: Mapping[str, object],
        transaction_id: str,
        previous_revision: str,
        target_revision: str,
    ) -> dict:
        source_stat = self._validate_destination()
        report, _ = inspect_agent_policy_mappings(
            proposed_policy,
            release_policy,
            runtime_policy_path=str(self.config_path),
            release_policy_path=f"release:{target_revision}",
        )
        if not report.compatible:
            raise PilotDeploymentError("config_migration_candidate_incompatible")
        backup_dir = self.config_path.parent / "backups"
        if backup_dir.is_symlink():
            raise PilotDeploymentError("config_migration_backup_symlink_rejected")
        backup_dir.mkdir(mode=0o750, parents=False, exist_ok=True)
        if backup_dir.is_symlink() or not backup_dir.is_dir():
            raise PilotDeploymentError("config_migration_backup_directory_invalid")
        os.chown(
            backup_dir, source_stat.st_uid, source_stat.st_gid,
            follow_symlinks=False,
        )
        os.chmod(backup_dir, 0o750, follow_symlinks=False)
        backup_name = (
            f"{self.config_path.name}.before-{transaction_id}-"
            f"{previous_revision[:12]}-to-{target_revision[:12]}.json"
        )
        backup = backup_dir / backup_name
        if not atomic_copy_file(self.config_path, backup):
            raise PilotDeploymentError("config_migration_backup_exists")
        os.chown(backup, source_stat.st_uid, source_stat.st_gid, follow_symlinks=False)
        os.chmod(backup, stat.S_IMODE(source_stat.st_mode), follow_symlinks=False)
        os.utime(
            backup,
            ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns),
            follow_symlinks=False,
        )
        backup_descriptor = os.open(
            backup, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            os.fsync(backup_descriptor)
        finally:
            os.close(backup_descriptor)
        sync_directory(backup_dir)

        encoded = (
            json.dumps(proposed_policy, ensure_ascii=False, indent=2, sort_keys=True)
            + "\n"
        ).encode("utf-8")
        self._atomic_replace(encoded, source_stat)
        installed = self._read_policy()
        post_report, _ = inspect_agent_policy_mappings(
            installed,
            release_policy,
            runtime_policy_path=str(self.config_path),
            release_policy_path=f"release:{target_revision}",
        )
        if not post_report.compatible:
            raise PilotDeploymentError("config_migration_postcheck_failed")
        return {
            "config": self.config_path.name,
            "backup": str(backup),
            "backup_name": backup.name,
            "post_compatible": True,
        }

    def _validate_destination(self):
        if self.config_path.is_symlink():
            raise PilotDeploymentError("config_migration_symlink_rejected")
        try:
            value = os.lstat(self.config_path)
        except OSError as error:
            raise PilotDeploymentError("config_migration_source_unavailable") from error
        if not stat.S_ISREG(value.st_mode):
            raise PilotDeploymentError("config_migration_source_not_regular")
        if value.st_mode & 0o022:
            raise PilotDeploymentError("config_migration_source_writable_by_non_owner")
        if os.geteuid() == 0 and value.st_uid != 0:
            raise PilotDeploymentError("config_migration_source_not_root_owned")
        parents = (self.config_path.parent, *self.config_path.parent.parents)
        if (
            any(path != Path("/") and path.is_symlink() for path in parents)
            or not self.config_path.parent.is_dir()
        ):
            raise PilotDeploymentError("config_migration_parent_invalid")
        return value

    def _read_policy(self) -> dict:
        try:
            value = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise PilotDeploymentError("config_migration_policy_unreadable") from error
        if not isinstance(value, dict):
            raise PilotDeploymentError("config_migration_policy_invalid")
        return value

    def _atomic_replace(self, content: bytes, original) -> None:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.config_path.name}.",
            suffix=".deploy.tmp",
            dir=str(self.config_path.parent),
        )
        temporary = Path(temporary_name)
        try:
            os.fchmod(descriptor, stat.S_IMODE(original.st_mode))
            os.fchown(descriptor, original.st_uid, original.st_gid)
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = -1
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            if self.config_path.is_symlink():
                raise PilotDeploymentError("config_migration_symlink_rejected")
            current = os.lstat(self.config_path)
            if (
                current.st_dev != original.st_dev
                or current.st_ino != original.st_ino
                or current.st_uid != original.st_uid
                or current.st_gid != original.st_gid
                or stat.S_IMODE(current.st_mode) != stat.S_IMODE(original.st_mode)
            ):
                raise PilotDeploymentError("config_migration_source_changed")
            os.replace(temporary, self.config_path)
            sync_directory(self.config_path.parent)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            temporary.unlink(missing_ok=True)


class PilotDeploymentOrchestrator:
    """One fail-closed transaction around existing trusted pilot primitives."""

    def __init__(
        self,
        *,
        manager: PilotReleaseManager,
        principal: Principal,
        runtime_agent_config: Path,
        service: SystemdServiceController,
        maintenance: DeploymentMaintenanceController,
        deployment_store: PilotDeploymentStore,
        host_verifier: Callable[[], object],
        config_migrator: Optional[AgentConfigMigrator] = None,
        privilege_probe: Callable[[], int] = os.geteuid,
    ) -> None:
        self.manager = manager
        self.principal = principal
        self.runtime_agent_config = Path(runtime_agent_config).absolute()
        self.service = service
        self.maintenance = maintenance
        self.store = deployment_store
        self.host_verifier = host_verifier
        self.config_migrator = config_migrator or AgentConfigMigrator(
            self.runtime_agent_config
        )
        self.privilege_probe = privilege_probe
        self.runtime = RuntimeStore(manager.projects_root)

    def plan(self, revision: str) -> dict:
        exact = self._exact_revision(revision)
        target_policy = self.manager.revision_agent_policy(exact)
        runtime_policy = self._read_runtime_policy()
        migration = plan_safe_agent_policy_narrowing(
            runtime_policy,
            target_policy,
            runtime_policy_path=str(self.runtime_agent_config),
            release_policy_path=f"git:{exact}:config/agents.pilot.example.json",
        )
        release_status = self.manager.status(principal=self.principal)
        pointer = self.manager.store.pointer()
        previous_record = (
            self.manager.store.get_release(pointer.active_release_id)
            if pointer is not None else None
        )
        recovery_compatible = False
        recovery_issues = ["active_release_missing"]
        if previous_record is not None:
            previous_policy_path = (
                Path(previous_record.prefix)
                / "app" / "config" / "agents.pilot.example.json"
            )
            try:
                previous_policy = self._read_json_regular(previous_policy_path)
                candidate = migration.proposed_policy or runtime_policy
                previous_report, _ = inspect_agent_policy_mappings(
                    candidate,
                    previous_policy,
                    runtime_policy_path=str(self.runtime_agent_config),
                    release_policy_path=str(previous_policy_path),
                )
                recovery_compatible = previous_report.compatible
                recovery_issues = [item.code for item in previous_report.issues]
            except (OSError, ValueError, PilotDeploymentError):
                recovery_issues = ["previous_release_policy_unreadable"]
        backup = self.manager.state.latest_verification()
        service_state = self.service.state()
        maintenance = self.manager.state.maintenance()
        blockers = []
        if pointer is None:
            blockers.append("active_release_missing")
        if release_status.get("issues"):
            blockers.append("release_metadata_issues_present")
        if release_status.get("unfinished_operations"):
            blockers.append("unfinished_release_operation_present")
        if previous_record is not None and previous_record.status != PilotReleaseStatus.ACTIVE:
            blockers.append("active_release_record_invalid")
        try:
            pointer_target = self.manager.current_pointer.resolve(strict=True)
            if previous_record is None or pointer_target != Path(previous_record.prefix):
                blockers.append("active_release_pointer_ambiguous")
        except OSError:
            blockers.append("active_release_pointer_ambiguous")
        if service_state != "active":
            blockers.append("service_must_be_active_before_deploy")
        if backup is None or backup.result not in {"verified", "restore_verified"}:
            blockers.append("verified_backup_required")
        if migration.required and not migration.auto_proposable:
            blockers.append("manual_config_migration_required")
        if not recovery_compatible:
            blockers.append("previous_release_config_recovery_unproven")
        already_active = bool(pointer and pointer.active_revision == exact)
        if already_active:
            blockers = ["target_revision_already_active"]
        status = (
            "blocked"
            if blockers or migration.required
            else "ready"
        )
        config_actions = []
        if migration.required:
            config_actions.append(
                "back up and atomically narrow agents.json"
                if migration.auto_proposable
                else "manually reconcile agents.json before deployment"
            )
        return {
            "schema_version": 1,
            "status": status,
            "stage": "plan",
            "revision": exact,
            "release_id": f"release_{exact}",
            "previous_release_id": pointer.active_release_id if pointer else None,
            "previous_revision": pointer.active_revision if pointer else None,
            "service_state": service_state,
            "maintenance_state": (
                maintenance.to_dict() if maintenance else {"enabled": False}
            ),
            "config_compatibility": migration.compatibility.to_dict(),
            "config_migration_required": migration.required,
            "config_migration": migration.to_dict(),
            "migration_approval_required": migration.required,
            "recovery_compatible_with_previous": recovery_compatible,
            "recovery_compatibility_issues": recovery_issues,
            "backup_verified": bool(
                backup and backup.result in {"verified", "restore_verified"}
            ),
            "expected_actions": [
                "acquire deployment lock", "enter maintenance", "stop virtuoso.service",
                "prepare immutable release",
                *config_actions,
                "validate release", "activate release", "start virtuoso.service",
                "verify build identity", "verify host", "exit maintenance",
            ],
            "blockers": blockers,
            "mutation_performed": False,
        }

    def deploy(self, revision: str, *, approve_config_migration: bool = False) -> dict:
        initial = self.plan(revision)
        if initial["config_migration_required"] and not approve_config_migration:
            return initial
        if initial["blockers"]:
            return initial
        if self.privilege_probe() != 0:
            raise PilotDeploymentError("pilot_deployment_requires_root")
        exact = initial["revision"]
        transaction_id = f"deployment_{uuid.uuid4().hex}"
        try:
            lock = self.store.lock(transaction_id, timeout_seconds=0.0)
            lock.acquire()
        except Exception as error:
            raise PilotDeploymentError("pilot_deployment_already_running") from error
        try:
            current = self.plan(exact)
            if current["config_migration_required"] and not approve_config_migration:
                return current
            if current["blockers"]:
                return current
            return self._apply(
                current,
                transaction_id=transaction_id,
                migration_approved=bool(approve_config_migration),
            )
        finally:
            lock.release()

    def _apply(self, plan: dict, *, transaction_id: str, migration_approved: bool) -> dict:
        exact = plan["revision"]
        previous_id = plan["previous_release_id"]
        previous_revision = plan["previous_revision"]
        initial_maintenance = self.manager.state.maintenance()
        initial_maintenance_enabled = bool(
            initial_maintenance and initial_maintenance.enabled
        )
        record = {
            "schema_version": 1,
            "transaction_id": transaction_id,
            "status": "running",
            "stage": "preflight",
            "principal": self.principal.principal_id,
            "revision": exact,
            "release_id": plan["release_id"],
            "previous_release_id": previous_id,
            "previous_revision": previous_revision,
            "started_at": utc_now(),
            "completed_at": None,
            "config_compatibility": bool(
                plan["config_compatibility"]["compatible"]
            ),
            "config_compatibility_after": bool(
                plan["config_compatibility"]["compatible"]
            ),
            "config_migration_required": plan["config_migration_required"],
            "config_migration_approved": migration_approved,
            "config_backup": None,
            "activation_result": None,
            "service_verification": None,
            "host_verification": None,
            "recovery_status": "not_required",
            "recovery_action": None,
            "maintenance_entered_by_transaction": False,
            "maintenance_state": (
                "enabled" if initial_maintenance_enabled else "disabled"
            ),
            "stages": [],
            "error": None,
        }
        self.store.create(record)
        self._event("pilot.deployment.started", record)
        entered = False
        config_changed = False
        try:
            if not initial_maintenance_enabled:
                self._stage(record, "maintenance_enter")
                self.maintenance.enter(
                    f"pilot deployment {transaction_id} to {exact}",
                    principal=self.principal,
                )
                entered = True
                record["maintenance_entered_by_transaction"] = True
                record["maintenance_state"] = "enabled"
                self._write(record)
            self._stage(record, "service_stop")
            self.service.stop()

            self._stage(record, "release_prepare")
            try:
                release = self.manager.store.get_release(plan["release_id"])
                if release.revision != exact or release.status != PilotReleaseStatus.PREPARED:
                    raise PilotDeploymentError("existing_release_not_reusable")
            except FileNotFoundError:
                release = self.manager.prepare(exact, principal=self.principal)

            target_policy_path = (
                Path(release.prefix) / "app" / "config" / "agents.pilot.example.json"
            )
            target_policy = self._read_json_regular(target_policy_path)
            runtime_policy = self._read_runtime_policy()
            migration = plan_safe_agent_policy_narrowing(
                runtime_policy,
                target_policy,
                runtime_policy_path=str(self.runtime_agent_config),
                release_policy_path=str(target_policy_path),
            )
            if migration.required:
                if not migration_approved or not migration.auto_proposable or migration.proposed_policy is None:
                    raise PilotDeploymentError("config_migration_not_authorized")
                previous = self.manager.store.get_release(previous_id)
                previous_policy = self._read_json_regular(
                    Path(previous.prefix) / "app" / "config" / "agents.pilot.example.json"
                )
                recovery_report, _ = inspect_agent_policy_mappings(
                    migration.proposed_policy,
                    previous_policy,
                    runtime_policy_path=str(self.runtime_agent_config),
                    release_policy_path=f"release:{previous_revision}",
                )
                if not recovery_report.compatible:
                    raise PilotDeploymentError("config_migration_recovery_incompatible")
                self._stage(record, "config_migration")
                result = self.config_migrator.apply(
                    proposed_policy=migration.proposed_policy,
                    release_policy=target_policy,
                    transaction_id=transaction_id,
                    previous_revision=previous_revision,
                    target_revision=exact,
                )
                config_changed = True
                record["config_backup"] = result["backup_name"]
                record["config_compatibility_after"] = True
                self._write(record)

            self._stage(record, "release_validate")
            self.manager.validate(release.release_id, exact, principal=self.principal)
            self._stage(record, "release_activate")
            pointer = self.manager.activate(
                release.release_id, exact, principal=self.principal
            )
            record["activation_result"] = pointer.active_release_id
            self._write(record)

            self._stage(record, "service_start")
            self.service.start()
            self._stage(record, "build_identity_verify")
            identity = application_identity(
                Path(pointer.active_prefix) / "app", self.manager.projects_root
            )
            if identity.build_revision != exact:
                raise PilotDeploymentError("pilot_deployment_build_identity_mismatch")
            self._stage(record, "host_verify")
            host = self.host_verifier()
            host_status = self._verification_status(host)
            record["host_verification"] = host_status
            record["service_verification"] = self.service.state()
            self._write(record)
            if host_status == PilotCheckStatus.FAIL.value:
                raise PilotDeploymentError("pilot_deployment_host_verification_failed")
            if record["service_verification"] != "active":
                raise PilotDeploymentError("pilot_deployment_service_not_active")

            if entered:
                self._stage(record, "maintenance_exit")
                self.maintenance.exit(
                    f"pilot deployment {transaction_id} verified",
                    principal=self.principal,
                )
                record["maintenance_state"] = "disabled"
            record.update({
                "status": "success",
                "stage": "complete",
                "completed_at": utc_now(),
                "recovery_status": "not_required",
            })
            self._write(record)
            self._event("pilot.deployment.succeeded", record)
            return self._result(record)
        except Exception as error:
            record["error"] = self._safe_error(error)
            recovered = self._recover(
                record,
                previous_id=previous_id,
                previous_revision=previous_revision,
                target_id=plan["release_id"],
                target_revision=exact,
                config_changed=config_changed,
                entered=entered,
            )
            record["completed_at"] = utc_now()
            record["status"] = (
                "failed_recovered" if recovered else "failed_maintenance_required"
            )
            record["stage"] = "recovery_complete" if recovered else "recovery_failed"
            self._write(record)
            self._event("pilot.deployment.failed", record)
            return self._result(record)

    def _recover(
        self,
        record: dict,
        *,
        previous_id: str,
        previous_revision: str,
        target_id: str,
        target_revision: str,
        config_changed: bool,
        entered: bool,
    ) -> bool:
        record["recovery_status"] = "running"
        record["recovery_action"] = "restore_previous_release_service"
        self._write(record)
        try:
            pointer = self.manager.store.pointer()
            operations, issues = self.manager.store.operations()
            unfinished = [item for item in operations if item.status == "started"]
            if issues:
                raise PilotDeploymentError("release_operation_journal_ambiguous")
            service_state = self.service.state()
            must_quiesce = bool(
                unfinished
                or pointer is None
                or pointer.active_release_id != previous_id
            )
            if must_quiesce and service_state == "active":
                self.service.stop()
            for operation in unfinished:
                if operation.release_id != target_id:
                    raise PilotDeploymentError("unrelated_release_operation_unfinished")
                self.manager.reconcile(operation.operation_id, principal=self.principal)
            pointer = self.manager.store.pointer()
            if pointer is None:
                raise PilotDeploymentError("recovery_release_pointer_missing")
            if pointer.active_release_id == target_id:
                previous = self.manager.store.get_release(previous_id)
                self.manager.validate(previous_id, previous_revision, principal=self.principal)
                rollback = self.manager.rollback_plan(
                    previous_id, previous_revision, principal=self.principal
                )
                if rollback["status"] != "eligible":
                    raise PilotDeploymentError("recovery_rollback_ineligible")
                self.manager.activate(
                    previous_id,
                    previous_revision,
                    principal=self.principal,
                    rollback=True,
                )
            elif pointer.active_release_id != previous_id:
                raise PilotDeploymentError("recovery_release_pointer_ambiguous")
            if self.service.state() != "active":
                self.service.start()
            host_status = self._verification_status(self.host_verifier())
            record["host_verification"] = host_status
            record["service_verification"] = self.service.state()
            if (
                host_status == PilotCheckStatus.FAIL.value
                or record["service_verification"] != "active"
            ):
                raise PilotDeploymentError("recovery_host_verification_failed")
            if entered:
                self.maintenance.exit(
                    f"pilot deployment {record['transaction_id']} failed but recovered",
                    principal=self.principal,
                )
                record["maintenance_state"] = "disabled"
            record["recovery_status"] = "recovered"
            record["recovery_action"] = (
                "previous_release_running_with_narrowed_config"
                if config_changed
                else "previous_release_running"
            )
            return True
        except Exception as recovery_error:
            try:
                record["service_verification"] = self.service.state()
            except Exception:
                record["service_verification"] = "unknown"
            record["recovery_status"] = "maintenance_required"
            record["recovery_action"] = "operator_reconciliation_required"
            record["maintenance_state"] = "enabled"
            record["error"] = (
                f"{record['error']};recovery:{self._safe_error(recovery_error)}"
            )[:500]
            return False

    def _stage(self, record: dict, stage: str) -> None:
        record["stage"] = stage
        record["stages"].append({"stage": stage, "at": utc_now()})
        self._write(record)

    def _write(self, record: dict) -> None:
        self.store.write(record)

    def _event(self, name: str, record: Mapping[str, object]) -> None:
        self.runtime.append_event(
            name,
            owner_id=self.principal.principal_id,
            payload={
                "transaction_id": record["transaction_id"],
                "revision": record["revision"],
                "release_id": record["release_id"],
                "previous_release_id": record["previous_release_id"],
                "status": record["status"],
                "stage": record["stage"],
                "config_compatibility": record["config_compatibility"],
                "config_compatibility_after": record["config_compatibility_after"],
                "config_migration_approved": record["config_migration_approved"],
                "config_backup": record["config_backup"],
                "activation_result": record["activation_result"],
                "service_verification": record["service_verification"],
                "host_verification": record["host_verification"],
                "recovery_status": record["recovery_status"],
                "recovery_action": record["recovery_action"],
            },
        )

    def _read_runtime_policy(self) -> dict:
        if self.runtime_agent_config.is_symlink():
            raise PilotDeploymentError("runtime_agent_config_symlink_rejected")
        return self._read_json_regular(self.runtime_agent_config)

    @staticmethod
    def _read_json_regular(path: Path) -> dict:
        source = Path(path)
        if source.is_symlink() or not source.is_file():
            raise PilotDeploymentError("agent_policy_file_invalid")
        try:
            value = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise PilotDeploymentError("agent_policy_file_unreadable") from error
        if not isinstance(value, dict):
            raise PilotDeploymentError("agent_policy_document_invalid")
        return value

    def _exact_revision(self, revision: str) -> str:
        value = str(revision).lower()
        if not EXACT_REVISION.fullmatch(value):
            raise PilotDeploymentError("pilot_deployment_revision_must_be_full_40_hex")
        return self.manager.resolve_revision(value)

    @staticmethod
    def _verification_status(report: object) -> str:
        status = getattr(report, "status", None)
        if hasattr(status, "value"):
            return str(status.value)
        if isinstance(report, Mapping):
            return str(report.get("status", "FAIL")).upper()
        return str(status or "FAIL").upper()

    @staticmethod
    def _safe_error(error: Exception) -> str:
        value = str(error) or error.__class__.__name__
        return ConservativeContextRedactor().redact_text(
            value.replace("\n", " "), max_chars=500
        )

    @staticmethod
    def _result(record: Mapping[str, object]) -> dict:
        return {
            "schema_version": 1,
            "status": record["status"],
            "stage": record["stage"],
            "transaction_id": record["transaction_id"],
            "release_id": record["release_id"],
            "previous_release_id": record["previous_release_id"],
            "revision": record["revision"],
            "config_compatibility": record["config_compatibility"],
            "config_compatibility_after": record["config_compatibility_after"],
            "config_migration_required": record["config_migration_required"],
            "config_backup": record["config_backup"],
            "service_state": record["service_verification"],
            "maintenance_state": record["maintenance_state"],
            "verification_status": record["host_verification"],
            "recovery_status": record["recovery_status"],
            "error": record["error"],
        }
