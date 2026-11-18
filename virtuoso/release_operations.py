"""Controlled immutable pilot release preparation and activation boundary."""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import grp
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Mapping, Optional, Sequence

from virtuoso.agents.policy import inspect_agent_policy_compatibility
from virtuoso.agents.registry import AgentRegistry
from virtuoso.configuration import Settings
from virtuoso.git_command import GitConfigRefused, git_argv, git_environment, preflight
from virtuoso.core.authorization import (
    AuthorizationService,
    Capability,
    Principal,
    PrincipalType,
)
from virtuoso.core.pilot import DeploymentIdentity, canonical_fingerprint
from virtuoso.core.pilot_release import (
    LegacyInstallEvidenceKind,
    PilotReleaseOperation,
    PilotReleasePointer,
    PilotReleaseRecord,
    PilotReleaseStatus,
    ReleaseCompatibilityStatus,
    REVISION_PATTERN,
)
from virtuoso.pilot_operations import parse_env_file
from virtuoso.storage.operation_journal import FilesystemOperationJournal
from virtuoso.storage.pilot_release_store import PilotReleaseStore
from virtuoso.storage.pilot_store import PilotStateStore


class PilotReleaseError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def run_command(
    argv: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            list(argv),
            cwd=cwd,
            env=dict(env) if env is not None else None,
            check=check,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=300,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        detail = getattr(error, "stderr", None) or str(error)
        raise PilotReleaseError(
            f"release_command_failed:{Path(argv[0]).name}:{str(detail)[:500]}"
        ) from error


def systemd_service_state(unit: str = "virtuoso.service") -> str:
    result = run_command(("systemctl", "is-active", unit), check=False)
    value = (result.stdout or result.stderr or "unknown").strip().lower()
    return value.splitlines()[0] if value else "unknown"


class PilotReleaseManager:
    """Human-controlled release lifecycle; never starts or stops the service."""

    def __init__(
        self,
        *,
        projects_root: Path,
        config_dir: Path,
        releases_root: Path,
        current_pointer: Path,
        source_root: Path,
        agent_runtime_root: Path,
        service_user: str,
        service_group: str,
        authorization: AuthorizationService,
        command_runner: Callable[..., subprocess.CompletedProcess] = run_command,
        service_state_probe: Callable[[], str] = systemd_service_state,
        revision_resolver: Optional[Callable[[str], str]] = None,
        release_builder: Optional[Callable[[Path, Path, str, DeploymentIdentity], None]] = None,
        activation_hook: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.projects_root = Path(projects_root).resolve()
        self.config_dir = Path(config_dir).resolve()
        self.releases_root = Path(releases_root).resolve()
        self.current_pointer = Path(current_pointer).absolute()
        self.source_root = Path(source_root).resolve()
        self.agent_runtime_root = Path(agent_runtime_root).resolve()
        self.service_user = service_user
        self.service_group = service_group
        self.authorization = authorization
        self.command_runner = command_runner
        self.service_state_probe = service_state_probe
        self.revision_resolver = revision_resolver or self._resolve_revision
        self.release_builder = release_builder or self._build_release
        self.activation_hook = activation_hook
        self.state = PilotStateStore(self.projects_root)
        self.store = PilotReleaseStore(
            self.projects_root, reader_group=self.service_group
        )
        self._validate_layout()

    def prepare(self, revision: str, *, principal: Principal) -> PilotReleaseRecord:
        self._require_mutation_controls(principal)
        exact_revision = self.resolve_revision(revision)
        if not REVISION_PATTERN.fullmatch(exact_revision):
            raise PilotReleaseError("release_revision_not_exact")
        identity = self._deployment_identity()
        release_id = f"release_{exact_revision}"
        target = self._release_prefix(exact_revision)
        with self.store.lock(f"prepare:{release_id}"):
            if target.exists() or target.is_symlink():
                raise PilotReleaseError("release_prefix_must_be_new_and_empty")
            try:
                self.store.get_release(release_id)
            except FileNotFoundError:
                pass
            else:
                raise PilotReleaseError("release_record_already_exists")
            self.releases_root.mkdir(parents=True, exist_ok=True)
            staging = Path(
                tempfile.mkdtemp(
                    prefix=f".{release_id}.incomplete.", dir=self.releases_root
                )
            )
            try:
                self.release_builder(staging, target, exact_revision, identity)
                if not (staging / "app").is_dir() or not (staging / "venv").is_dir():
                    raise PilotReleaseError("release_builder_output_invalid")
                os.replace(staging, target)
            except Exception:
                if staging.is_dir() and staging.parent == self.releases_root:
                    shutil.rmtree(staging)
                raise
            record = PilotReleaseRecord(
                1,
                release_id,
                exact_revision,
                str(target),
                utc_now(),
                principal.principal_id,
                identity.application_version,
                identity.architecture_version,
                ReleaseCompatibilityStatus.PENDING,
                "compatibility validation has not run",
                self._config_fingerprint(),
                self.store.pointer().active_release_id if self.store.pointer() else None,
                None,
                PilotReleaseStatus.PREPARED,
            )
            return self.store.write_release(record)

    def resolve_revision(self, revision: str) -> str:
        """Resolve only an exact full commit revision through the configured seam."""
        value = str(revision).lower()
        if not REVISION_PATTERN.fullmatch(value):
            raise PilotReleaseError("release_revision_must_be_full_hex")
        exact = self.revision_resolver(value)
        if exact != value or not REVISION_PATTERN.fullmatch(exact):
            raise PilotReleaseError("release_revision_resolution_mismatch")
        return exact

    def revision_agent_policy(self, revision: str) -> Mapping[str, object]:
        """Read and validate the immutable pilot policy from an exact commit."""
        exact = self.resolve_revision(revision)
        result = self._git(
            "-C", str(self.source_root), "show",
            f"{exact}:config/agents.pilot.example.json",
        )
        try:
            payload = json.loads(result.stdout)
            AgentRegistry.from_mapping(payload)
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise PilotReleaseError("release_revision_agent_policy_invalid") from error
        return payload

    def validate(self, release_id: str, revision: str, *, principal: Principal):
        self._require_operator(principal)
        record = self._exact_release(release_id, revision)
        if record.status == PilotReleaseStatus.ACTIVE:
            return record
        prefix = self._verified_release_prefix(record)
        checks = []
        validation_env_file = None
        reason = "release compatibility checks passed"
        try:
            build = self._read_build(prefix / "app" / "BUILD.json")
            deployment = self._deployment_identity()
            if (
                build.deployment_id != deployment.deployment_id
                or build.build_revision != record.revision
                or build.architecture_version != deployment.architecture_version
                or record.architecture_version != deployment.architecture_version
            ):
                raise PilotReleaseError("release_build_identity_incompatible")
            checks.append("build_identity")
            # Compare the shared operator policy to this target release's own
            # immutable baseline before invoking any configured agent probes.
            self._require_agent_policy_compatibility(prefix)
            environment = self._release_environment(prefix)
            self._verify_venv_permissions(prefix / "venv")
            checks.append("venv_permissions")
            self._run_as_service(
                (str(prefix / "venv" / "bin" / "python"), "--version"),
                cwd=prefix / "app",
                env=environment,
            )
            self._run_as_service(
                (
                    str(prefix / "venv" / "bin" / "python"),
                    "-c",
                    "import fastapi, virtuoso; print('release-import-ok')",
                ),
                cwd=prefix / "app",
                env=environment,
            )
            checks.extend(("python_runtime", "application_import"))
            validation_env_file = self._validation_environment_file(prefix)
            config_result = self._run_as_service(
                (
                    str(prefix / "venv" / "bin" / "python"),
                    str(prefix / "app" / "scripts" / "validate_pilot_config.py"),
                    "--env-file",
                    str(validation_env_file),
                    "--json",
                ),
                cwd=prefix / "app",
                env=environment,
            )
            config_report = json.loads(config_result.stdout)
            policy_check = next(
                (
                    item
                    for item in config_report.get("checks", [])
                    if item.get("name") == "agent_policy_compatibility"
                ),
                None,
            )
            if policy_check is not None and policy_check.get("status") != "PASS":
                raise PilotReleaseError("release_agent_policy_incompatible")
            if config_report.get("status") == "FAIL":
                raise PilotReleaseError("release_configuration_incompatible")
            checks.extend(("configuration", "agent_policy_compatibility"))
            preflight_result = self._run_as_service(
                (
                    str(prefix / "venv" / "bin" / "python"),
                    str(prefix / "app" / "scripts" / "pilot_preflight.py"),
                    "--env-file",
                    str(validation_env_file),
                    "--expected-user",
                    self.service_user,
                    "--json",
                ),
                cwd=prefix / "app",
                env=environment,
            )
            preflight = json.loads(preflight_result.stdout)
            if preflight.get("status") == "FAIL":
                raise PilotReleaseError("release_preflight_incompatible")
            remote = next(
                (item for item in preflight.get("checks", []) if item.get("name") == "remote_disabled_first"),
                None,
            )
            if remote is None or remote.get("status") != "PASS":
                raise PilotReleaseError("release_remote_gates_not_disabled")
            checks.extend(("agent_runtime", "remote_disabled"))
            probe_path = prefix / "app" / "scripts" / "probe_pilot_release.py"
            if probe_path.is_symlink() or not probe_path.is_file():
                raise PilotReleaseError("release_compatibility_probe_missing")
            probe = self._run_as_service(
                (
                    str(prefix / "venv" / "bin" / "python"),
                    str(probe_path),
                    "--repository-root", str(prefix / "app"),
                    "--projects-root", str(self.projects_root),
                    "--deployment-id", deployment.deployment_id,
                    "--architecture-version", str(deployment.architecture_version),
                ),
                cwd=prefix / "app",
                env=environment,
            )
            compatibility = json.loads(probe.stdout)
            if compatibility.get("status") != "PASS":
                raise PilotReleaseError("release_record_compatibility_failed")
            checks.extend(("record_readability", "policy_readability", "launcher_contract"))
        except (OSError, ValueError, PilotReleaseError) as error:
            reason = str(error)[:500] or error.__class__.__name__
            rejected = replace(
                record,
                compatibility_status=ReleaseCompatibilityStatus.FAIL,
                compatibility_reason=reason,
                config_fingerprint=self._config_fingerprint(),
            )
            self.store.write_release(rejected)
            raise PilotReleaseError(reason) from error
        finally:
            if validation_env_file is not None:
                validation_env_file.unlink(missing_ok=True)
        validated = replace(
            record,
            compatibility_status=ReleaseCompatibilityStatus.PASS,
            compatibility_reason=reason,
            config_fingerprint=self._config_fingerprint(),
        )
        self.store.write_release(validated)
        return {"release": validated.to_dict(), "checks": checks, "status": "PASS"}

    def activate(
        self,
        release_id: str,
        revision: str,
        *,
        principal: Principal,
        rollback: bool = False,
    ) -> PilotReleasePointer:
        self._require_mutation_controls(principal)
        with self.store.lock(f"activate:{release_id}"):
            record = self._exact_release(release_id, revision)
            pointer = self.store.pointer()
            if pointer is None:
                raise PilotReleaseError("release_adoption_required")
            if (
                pointer.active_release_id == release_id
                and self._pointer_target() == Path(record.prefix)
            ):
                return pointer
            if record.compatibility_status != ReleaseCompatibilityStatus.PASS:
                raise PilotReleaseError("release_validation_required")
            if record.config_fingerprint != self._config_fingerprint():
                raise PilotReleaseError("release_configuration_changed_after_validation")
            if rollback:
                if record.status != PilotReleaseStatus.SUPERSEDED:
                    raise PilotReleaseError("rollback_target_must_be_superseded")
            elif record.status != PilotReleaseStatus.PREPARED:
                raise PilotReleaseError("release_status_not_prepared")
            prefix = self._verified_release_prefix(record)
            self._require_agent_policy_compatibility(prefix)
            self._require_settled_journals()
            previous = self.store.get_release(pointer.active_release_id)
            if self._pointer_target() != Path(previous.prefix):
                raise PilotReleaseError("current_release_pointer_ambiguous")
            intent = {
                "release_id": record.release_id,
                "revision": record.revision,
                "target_prefix": record.prefix,
                "previous_release_id": previous.release_id,
                "previous_prefix": previous.prefix,
                "rollback": bool(rollback),
            }
            operation = self.store.start_operation(
                PilotReleaseOperation(
                    1,
                    self._operation_id("release_activation", intent),
                    "release_activation",
                    record.release_id,
                    intent,
                    utc_now(),
                )
            )
            if operation.status == "committed":
                return self.store.pointer()
            self._atomic_switch(Path(record.prefix))
            if self.activation_hook:
                self.activation_hook("pointer_switched")
            return self._finish_operation(operation)

    def reconcile(self, operation_id: str, *, principal: Principal) -> PilotReleasePointer:
        self._require_mutation_controls(principal)
        with self.store.lock(f"reconcile:{operation_id}"):
            operation = self.store.get_operation(operation_id)
            if operation.status == "committed":
                pointer = self.store.pointer()
                if pointer is None or pointer.active_release_id != operation.release_id:
                    raise PilotReleaseError("committed_release_operation_ambiguous")
                return pointer
            intent = dict(operation.intent)
            target = Path(str(intent["target_prefix"]))
            current = self._pointer_target(allow_missing=True)
            previous = Path(str(intent["previous_prefix"])) if intent.get("previous_prefix") else None
            if current == target:
                pass
            elif current == previous or (current is None and operation.operation_type == "release_adoption"):
                self._atomic_switch(target)
            else:
                raise PilotReleaseError("release_activation_pointer_ambiguous")
            return self._finish_operation(operation)

    def adopt_current(self, legacy_prefix: Path, *, principal: Principal) -> PilotReleasePointer:
        self._require_mutation_controls(principal)
        requested_source = Path(legacy_prefix).absolute()
        if requested_source.is_symlink() or not requested_source.is_dir():
            raise PilotReleaseError("legacy_release_prefix_invalid")
        source = requested_source.resolve()
        evidence_kind, build = self._classify_legacy_install(source)
        revision = build.build_revision
        if not REVISION_PATTERN.fullmatch(revision):
            raise PilotReleaseError("legacy_release_revision_invalid")
        release_id = f"release_{revision}"
        target = self._release_prefix(revision)
        with self.store.lock(f"adopt:{release_id}"):
            releases, release_issues = self.store.releases()
            operations, operation_issues = self.store.operations()
            if release_issues or operation_issues or releases or operations:
                raise PilotReleaseError("legacy_release_metadata_ambiguous")
            if self.store.pointer() is not None:
                raise PilotReleaseError("legacy_release_already_adopted")
            current = self._pointer_target(allow_missing=True)
            if evidence_kind == LegacyInstallEvidenceKind.PRE_MARKER and current is not None:
                raise PilotReleaseError("legacy_current_pointer_ambiguous")
            if current not in {None, source}:
                raise PilotReleaseError("legacy_current_pointer_ambiguous")
            if target.exists() or target.is_symlink():
                raise PilotReleaseError("legacy_release_destination_ambiguous")
            self.releases_root.mkdir(parents=True, exist_ok=True)
            staging = Path(
                tempfile.mkdtemp(
                    prefix=f".{release_id}.adopt.incomplete.", dir=self.releases_root
                )
            )
            staging.rmdir()
            shutil.copytree(source, staging, symlinks=True)
            os.replace(staging, target)
            record = PilotReleaseRecord(
                1,
                release_id,
                revision,
                str(target),
                utc_now(),
                principal.principal_id,
                build.application_version,
                build.architecture_version,
                ReleaseCompatibilityStatus.PASS,
                (
                    "explicitly adopted verified pre-marker legacy release"
                    if evidence_kind == LegacyInstallEvidenceKind.PRE_MARKER
                    else "explicitly adopted verified marker-era release"
                ),
                self._config_fingerprint(),
                None,
                None,
                PilotReleaseStatus.PREPARED,
            )
            self.store.write_release(record)
            intent = {
                "release_id": release_id,
                "revision": revision,
                "target_prefix": str(target),
                "previous_release_id": None,
                "previous_prefix": str(source) if current == source else None,
                "rollback": False,
            }
            operation = self.store.start_operation(
                PilotReleaseOperation(
                    1,
                    self._operation_id("release_adoption", intent),
                    "release_adoption",
                    release_id,
                    intent,
                    utc_now(),
                )
            )
            self._atomic_switch(target)
            if self.activation_hook:
                self.activation_hook("pointer_switched")
            return self._finish_operation(operation)

    def _classify_legacy_install(
        self, source: Path
    ) -> tuple[LegacyInstallEvidenceKind, DeploymentIdentity]:
        app = source / "app"
        if app.is_symlink() or not app.is_dir():
            raise PilotReleaseError("legacy_release_shape_invalid")
        build = self._read_build(app / "BUILD.json")
        deployment = self._deployment_identity()
        if not self._legacy_identity_matches(build, deployment):
            raise PilotReleaseError("legacy_release_identity_ambiguous")
        marker = source / "INSTALLATION.json"
        if marker.exists() or marker.is_symlink():
            installation = self._read_build(marker)
            if installation != build:
                raise PilotReleaseError("legacy_release_identity_ambiguous")
            return LegacyInstallEvidenceKind.MARKER_ERA, build
        self._verify_pre_marker_shape(source)
        return LegacyInstallEvidenceKind.PRE_MARKER, build

    @staticmethod
    def _legacy_identity_matches(
        build: DeploymentIdentity, deployment: DeploymentIdentity
    ) -> bool:
        return (
            build.deployment_id == deployment.deployment_id
            and build.build_revision == deployment.build_revision
            and build.architecture_version == deployment.architecture_version
            and build.application_version == deployment.application_version
        )

    @staticmethod
    def _verify_pre_marker_shape(source: Path) -> None:
        expected_directories = (
            source / "app" / "scripts",
            source / "app" / "virtuoso",
            source / "venv",
            source / "venv" / "bin",
        )
        if any(path.is_symlink() or not path.is_dir() for path in expected_directories):
            raise PilotReleaseError("legacy_release_shape_invalid")
        expected_files = (
            source / "app" / "requirements.txt",
            source / "app" / "server.py",
            source / "app" / "virtuoso" / "__init__.py",
            source / "app" / "scripts" / "run_pilot_service.py",
            source / "venv" / "pyvenv.cfg",
        )
        if any(path.is_symlink() or not path.is_file() for path in expected_files):
            raise PilotReleaseError("legacy_release_shape_invalid")
        venv = source / "venv"
        bin_root = venv / "bin"
        python = bin_root / "python"
        if (
            venv.is_symlink()
            or not venv.is_dir()
            or bin_root.is_symlink()
            or not bin_root.is_dir()
            or not (python.is_symlink() or python.is_file())
            or not python.exists()
            or not os.access(python, os.X_OK)
        ):
            raise PilotReleaseError("legacy_release_venv_invalid")

    def rollback_plan(self, release_id: str, revision: str, *, principal: Principal):
        self._require_operator(principal, read_only=True)
        record = self._exact_release(release_id, revision)
        pointer = self.store.pointer()
        reasons = []
        if pointer is None or pointer.previous_release_id != release_id:
            reasons.append("target_is_not_previous_release")
        if record.status != PilotReleaseStatus.SUPERSEDED:
            reasons.append("target_is_not_superseded")
        if record.compatibility_status != ReleaseCompatibilityStatus.PASS:
            reasons.append("target_compatibility_not_passed")
        if record.config_fingerprint != self._config_fingerprint():
            reasons.append("configuration_changed_since_validation")
        try:
            self._require_runtime_controls()
        except PilotReleaseError as error:
            reasons.append(str(error))
        return {
            "status": "eligible" if not reasons else "blocked",
            "target_release_id": release_id,
            "target_revision": revision,
            "active_release_id": pointer.active_release_id if pointer else None,
            "reasons": reasons,
            "project_state_rollback": False,
        }

    def status(self, *, principal: Principal):
        self._require_operator(principal, read_only=True)
        releases, release_issues = self.store.releases()
        operations, operation_issues = self.store.operations()
        pointer = self.store.pointer()
        maintenance = self.state.maintenance()
        backup = self.state.latest_verification()
        return {
            "schema_version": 1,
            "active_release": pointer.to_dict() if pointer else None,
            "previous_release_id": pointer.previous_release_id if pointer else None,
            "releases": [item.to_dict() for item in sorted(releases, key=lambda item: item.prepared_at)],
            "unfinished_operations": [item.to_dict() for item in operations if item.status == "started"],
            "issues": [item.error for item in (*release_issues, *operation_issues)],
            "pointer_target": str(self._pointer_target(allow_missing=True)) if self._pointer_target(allow_missing=True) else None,
            "service_state": self.service_state_probe(),
            "maintenance": maintenance.to_dict() if maintenance else None,
            "backup_verification": backup.to_dict() if backup else None,
        }

    def _finish_operation(self, operation: PilotReleaseOperation) -> PilotReleasePointer:
        intent = dict(operation.intent)
        target = self.store.get_release(operation.release_id)
        previous_id = intent.get("previous_release_id")
        activated_at = utc_now()
        event_id = "event_" + hashlib.sha256(operation.operation_id.encode()).hexdigest()[:32]
        if previous_id and previous_id != target.release_id:
            previous = self.store.get_release(str(previous_id))
            self.store.write_release(
                replace(previous, status=PilotReleaseStatus.SUPERSEDED)
            )
        active = replace(
            target,
            previous_release_id=str(previous_id) if previous_id else None,
            activated_at=activated_at,
            status=PilotReleaseStatus.ACTIVE,
        )
        self.store.write_release(active)
        pointer = PilotReleasePointer(
            1,
            active.release_id,
            active.revision,
            active.prefix,
            active.previous_release_id,
            activated_at,
            event_id,
        )
        self.store.write_pointer(pointer)
        self.store.commit_operation(operation.operation_id, activated_at)
        return pointer

    def _require_mutation_controls(self, principal: Principal) -> None:
        self._require_operator(principal)
        self._require_runtime_controls()
        self.store.ensure_reader_access()

    def _require_operator(self, principal: Principal, *, read_only: bool = False) -> None:
        self.authorization.require(
            principal,
            Capability.OBSERVABILITY_READ if read_only else Capability.OPERATIONS_MAINTENANCE,
        )
        if principal.principal_type != PrincipalType.OPERATOR:
            raise PilotReleaseError("pilot_release_requires_human_operator")

    def _require_runtime_controls(self) -> None:
        maintenance = self.state.maintenance()
        if maintenance is None or not maintenance.enabled:
            raise PilotReleaseError("release_requires_maintenance_mode")
        service_state = self.service_state_probe().strip().lower()
        if service_state not in {"inactive", "failed"}:
            raise PilotReleaseError("release_requires_service_stopped")
        verification = self.state.latest_verification()
        if verification is None or verification.result not in {"verified", "restore_verified"}:
            raise PilotReleaseError("release_requires_verified_backup")

    def _require_settled_journals(self) -> None:
        operations, issues = self.store.operations()
        if issues or any(item.status == "started" for item in operations):
            raise PilotReleaseError("release_operation_journal_unsettled")
        if not self.projects_root.is_dir():
            raise PilotReleaseError("projects_root_unavailable")
        for child in sorted(self.projects_root.iterdir()):
            if not child.is_dir() or child.name.startswith(".") or not (child / ".git").exists():
                continue
            state = self.projects_root / ".virtuoso" / "projects" / child.name
            ai = state if state.is_dir() else child / ".ai"
            project = SimpleNamespace(
                project_name=child.name,
                project_path=child,
                state_dir=ai,
                ai_dir=ai,
                tasks_dir=ai / "tasks",
                assets_dir=ai / "assets",
                context_path=ai / "CONTEXT.md",
                conventions_path=ai / "conventions.md",
                handoff_path=ai / "handoff.md",
                log_path=ai / "audit.jsonl",
            )
            project_operations, project_issues = FilesystemOperationJournal(project).scan()
            if project_issues or any(item.status == "started" for item in project_operations):
                raise PilotReleaseError(f"project_operation_journal_unsettled:{child.name}")

    def _validate_layout(self) -> None:
        paths = {
            self.projects_root,
            self.config_dir,
            self.releases_root,
            self.current_pointer,
            self.agent_runtime_root,
        }
        if len(paths) != 5 or any(not item.is_absolute() or item == Path("/") for item in paths):
            raise PilotReleaseError("pilot_release_layout_invalid")
        if self.releases_root.is_symlink():
            raise PilotReleaseError("pilot_releases_root_symlink_rejected")
        if self.current_pointer.exists() and not self.current_pointer.is_symlink():
            raise PilotReleaseError("current_release_pointer_must_be_symlink")

    def _git(self, *arguments: str) -> subprocess.CompletedProcess:
        """A hardened git (virtuoso/git_command.py) through command_runner."""
        try:
            preflight(None, arguments)
        except GitConfigRefused as error:
            raise PilotReleaseError(f"release_command_failed:git:{error.code}") from error
        return self.command_runner(git_argv(arguments), env=git_environment())

    def _resolve_revision(self, revision: str) -> str:
        if not REVISION_PATTERN.fullmatch(revision):
            raise PilotReleaseError("release_revision_must_be_full_hex")
        result = self._git(
            "-C", str(self.source_root), "rev-parse", "--verify", f"{revision}^{{commit}}"
        )
        exact = result.stdout.strip().lower()
        if exact != revision:
            raise PilotReleaseError("release_revision_resolution_mismatch")
        return exact

    def _release_prefix(self, revision: str) -> Path:
        target = self.releases_root / revision
        if target.parent != self.releases_root:
            raise PilotReleaseError("release_prefix_escape")
        return target

    def _exact_release(self, release_id: str, revision: str) -> PilotReleaseRecord:
        if not REVISION_PATTERN.fullmatch(str(revision)):
            raise PilotReleaseError("release_revision_must_be_full_hex")
        record = self.store.get_release(release_id)
        if record.revision != revision or record.release_id != f"release_{revision}":
            raise PilotReleaseError("release_identity_mismatch")
        return record

    def _verified_release_prefix(self, record: PilotReleaseRecord) -> Path:
        prefix = Path(record.prefix)
        expected = self._release_prefix(record.revision)
        if prefix != expected or prefix.is_symlink() or not prefix.is_dir():
            raise PilotReleaseError("release_prefix_invalid_or_missing")
        return prefix

    def _deployment_identity(self) -> DeploymentIdentity:
        identity = self.state.deployment()
        if identity is None:
            raise PilotReleaseError("deployment_identity_missing")
        return identity

    @staticmethod
    def _read_build(path: Path) -> DeploymentIdentity:
        if path.is_symlink() or not path.is_file():
            raise PilotReleaseError("release_build_identity_missing")
        try:
            return DeploymentIdentity.from_dict(
                json.loads(path.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
            raise PilotReleaseError("release_build_identity_invalid") from error

    def _config_fingerprint(self) -> str:
        if self.config_dir.is_symlink() or not self.config_dir.is_dir():
            raise PilotReleaseError("release_config_directory_invalid")
        entries = {}
        for path in sorted(self.config_dir.iterdir()):
            if path.is_symlink():
                raise PilotReleaseError("release_config_symlink_rejected")
            if not path.is_file():
                continue
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            entries[path.name] = f"sha256:{digest}"
        if "virtuoso.env" not in entries:
            raise PilotReleaseError("release_environment_missing")
        return canonical_fingerprint({"files": entries})

    def _require_agent_policy_compatibility(self, prefix: Path) -> None:
        values = dict(os.environ)
        values.update(parse_env_file(self.config_dir / "virtuoso.env"))
        values["VIRTUOSO_REPOSITORY_ROOT"] = str(prefix / "app")
        values["VIRTUOSO_PROJECTS_ROOT"] = str(self.projects_root)
        settings = Settings.from_environment(values)
        report, _ = inspect_agent_policy_compatibility(
            settings.agent_config,
            release_policy_path=(
                prefix / "app" / "config" / "agents.pilot.example.json"
            ),
        )
        if not report.compatible:
            codes = ",".join(item.code for item in report.issues[:5])
            raise PilotReleaseError(
                f"release_agent_policy_incompatible:{codes or 'unknown'}"
            )

    def _release_environment(self, prefix: Path) -> dict[str, str]:
        values = dict(os.environ)
        values.update(parse_env_file(self.config_dir / "virtuoso.env"))
        values["VIRTUOSO_REPOSITORY_ROOT"] = str(prefix / "app")
        values["VIRTUOSO_PROJECTS_ROOT"] = str(self.projects_root)
        values["VIRTUOSO_RELEASE_EXPECTED_DEPLOYMENT_ID"] = self._deployment_identity().deployment_id
        values["VIRTUOSO_RELEASE_EXPECTED_ARCHITECTURE"] = "24"
        values["VIRTUOSO_RELEASE_AGENT_RUNTIME_ROOT"] = str(self.agent_runtime_root)
        values["HOME"] = str(self.projects_root.parent / "service-home")
        values["PATH"] = os.pathsep.join(
            (
                str(self.agent_runtime_root / "bin"),
                "/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/bin",
            )
        )
        values.pop("PYTHONPATH", None)
        return values

    def _validation_environment_file(self, prefix: Path) -> Path:
        values = parse_env_file(self.config_dir / "virtuoso.env")
        values["VIRTUOSO_REPOSITORY_ROOT"] = str(prefix / "app")
        values["VIRTUOSO_PROJECTS_ROOT"] = str(self.projects_root)
        handle, raw_path = tempfile.mkstemp(prefix="virtuoso-release-env.", text=True)
        path = Path(raw_path)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                for name in sorted(values):
                    value = values[name]
                    if "\n" in value or "\r" in value:
                        raise PilotReleaseError("release_environment_value_invalid")
                    stream.write(f"{name}={value}\n")
            group_gid = grp.getgrnam(self.service_group).gr_gid
            os.chown(path, os.getuid(), group_gid, follow_symlinks=False)
            os.chmod(path, 0o640, follow_symlinks=False)
            return path
        except Exception:
            path.unlink(missing_ok=True)
            raise

    def _run_as_service(self, argv, *, cwd: Path, env=None):
        try:
            uid = pwd.getpwnam(self.service_user).pw_uid
            grp.getgrnam(self.service_group)
        except KeyError as error:
            raise PilotReleaseError("release_service_account_missing") from error
        command = tuple(argv)
        if os.geteuid() == 0 and uid != 0:
            command = (
                "runuser", "--user", self.service_user, "--group", self.service_group,
                "--", *command,
            )
        elif os.geteuid() != uid:
            raise PilotReleaseError("release_validation_requires_root_or_service_user")
        return self.command_runner(command, cwd=cwd, env=env)

    def _verify_venv_permissions(self, venv: Path) -> None:
        try:
            group_gid = grp.getgrnam(self.service_group).gr_gid
        except KeyError as error:
            raise PilotReleaseError("release_service_group_missing") from error
        metadata = (venv / "pyvenv.cfg").stat()
        if metadata.st_gid != group_gid or not metadata.st_mode & 0o040:
            raise PilotReleaseError("release_venv_not_service_readable")
        python = venv / "bin" / "python"
        if not (python.is_symlink() or python.is_file()):
            raise PilotReleaseError("release_venv_python_missing")
        for directory, names, files in os.walk(venv, followlinks=False):
            current = Path(directory)
            if current.stat().st_mode & 0o002:
                raise PilotReleaseError("release_venv_world_writable")
            for name in (*names, *files):
                path = current / name
                if path.is_symlink():
                    continue
                if path.stat().st_mode & 0o002:
                    raise PilotReleaseError("release_venv_world_writable")

    def _build_release(
        self,
        staging: Path,
        final: Path,
        revision: str,
        deployment: DeploymentIdentity,
    ) -> None:
        if os.geteuid() != 0:
            raise PilotReleaseError("release_prepare_requires_root")
        archive = staging / "source.tar"
        app = staging / "app"
        venv = staging / "venv"
        app.mkdir()
        self._git(
            "-C", str(self.source_root), "archive", "--format=tar", f"--output={archive}", revision
        )
        self.command_runner(("tar", "-xf", str(archive), "-C", str(app)))
        archive.unlink()
        self.command_runner(("python3", "-m", "venv", str(venv)))
        self.command_runner(
            (
                str(venv / "bin" / "python"), "-m", "pip", "install",
                "--disable-pip-version-check", "--requirement", str(app / "requirements.txt"),
            )
        )
        build = DeploymentIdentity(
            1,
            deployment.deployment_id,
            deployment.application_version,
            revision,
            deployment.architecture_version,
            utc_now(),
        )
        payload = json.dumps(build.to_dict(), indent=2, sort_keys=True) + "\n"
        (app / "BUILD.json").write_text(payload, encoding="utf-8")
        (staging / "INSTALLATION.json").write_text(payload, encoding="utf-8")
        self.command_runner(
            (
                "python3", str(app / "scripts" / "relocate_pilot_venv.py"),
                "--venv", str(venv), "--from-prefix", str(venv),
                "--to-prefix", str(final / "venv"),
            )
        )
        self.command_runner(
            (
                "python3", str(app / "scripts" / "normalize_pilot_venv_permissions.py"),
                "--venv", str(venv), "--owner", "root", "--group", self.service_group,
            )
        )
        self._normalize_application(app)
        os.chown(staging, 0, 0, follow_symlinks=False)
        os.chmod(staging, 0o755, follow_symlinks=False)
        installation = staging / "INSTALLATION.json"
        os.chown(installation, 0, 0, follow_symlinks=False)
        os.chmod(installation, 0o644, follow_symlinks=False)

    @staticmethod
    def _normalize_application(root: Path) -> None:
        for directory, names, files in os.walk(root, topdown=True, followlinks=False):
            current = Path(directory)
            if not current.is_symlink():
                os.chown(current, 0, 0, follow_symlinks=False)
                os.chmod(current, 0o755, follow_symlinks=False)
            names[:] = [name for name in names if not (current / name).is_symlink()]
            for name in files:
                path = current / name
                if path.is_symlink():
                    continue
                mode = path.stat().st_mode & 0o777
                os.chown(path, 0, 0, follow_symlinks=False)
                os.chmod(path, mode & ~0o022, follow_symlinks=False)

    def _pointer_target(self, *, allow_missing: bool = False):
        if not self.current_pointer.exists() and not self.current_pointer.is_symlink():
            if allow_missing:
                return None
            raise PilotReleaseError("current_release_pointer_missing")
        if not self.current_pointer.is_symlink():
            raise PilotReleaseError("current_release_pointer_invalid")
        raw = os.readlink(self.current_pointer)
        target = Path(raw)
        if not target.is_absolute():
            target = self.current_pointer.parent / target
        return target.resolve()

    def _atomic_switch(self, target: Path) -> None:
        target = target.resolve()
        try:
            target.relative_to(self.releases_root)
        except ValueError as error:
            raise PilotReleaseError("release_pointer_target_escape") from error
        if target.parent != self.releases_root or target.is_symlink() or not target.is_dir():
            raise PilotReleaseError("release_pointer_target_invalid")
        if self.current_pointer.exists() and not self.current_pointer.is_symlink():
            raise PilotReleaseError("current_release_pointer_invalid")
        self.current_pointer.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.current_pointer.parent / f".{self.current_pointer.name}.{uuid.uuid4().hex}.tmp"
        os.symlink(str(target), temporary)
        try:
            os.replace(temporary, self.current_pointer)
        finally:
            if temporary.is_symlink():
                temporary.unlink()
        if self._pointer_target() != target:
            raise PilotReleaseError("release_pointer_switch_verification_failed")

    @staticmethod
    def _operation_id(operation_type: str, intent: Mapping[str, object]) -> str:
        encoded = json.dumps(
            {"operation_type": operation_type, "intent": dict(intent)},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return "operation_" + hashlib.sha256(encoded).hexdigest()[:24]
