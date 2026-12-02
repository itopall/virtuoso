"""Read-only host checks and explicit single-host backup/restore operations."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Optional, Sequence, Tuple

from virtuoso.agents.capabilities import requires_workspace_mutation
from virtuoso.agents.policy import inspect_agent_policy_compatibility
from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.analyzers.registry import AnalyzerRegistry
from virtuoso.agent_box import AGENT_BOX_REQUIRED, AgentBoxPolicy, BoxAvailability, box_available
from virtuoso.configuration import Settings
from virtuoso.git_command import DEFAULT_PROTOCOLS, GitConfigRefused, run_git_subprocess
from virtuoso.core.models import PublishStatus, TaskStatus
from virtuoso.core.pilot import (
    BackupManifest,
    BackupVerificationRecord,
    ConfigValidationReport,
    DeploymentIdentity,
    HostPreflightReport,
    PilotCheck,
    PilotCheckStatus,
)
from virtuoso.core.planning import PlanIntegrationStatus, PlanPublishStatus
from virtuoso.core.redaction import ConservativeContextRedactor
from virtuoso.core.remote_delivery import PullRequestStatus, RemoteDeliveryStatus
from virtuoso.core.validation import ValidationProfile
from virtuoso.planners.registry import PlannerRegistry
from virtuoso.reviewers.registry import ReviewerRegistry
from virtuoso.storage.authorization_policy import load_authorization_policy
from virtuoso.storage.operation_journal import FilesystemOperationJournal
from virtuoso.storage.pilot_store import PilotStateStore
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_policy_store import ProjectPolicyStore
from virtuoso.storage.publish_store import PublishStore
from virtuoso.storage.remote_delivery_store import RemoteDeliveryStore
from virtuoso.storage.retention import load_retention_policy
from virtuoso.storage.runtime import RuntimeStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.workspace_store import WorkspaceStore


PROJECT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
SECRET_KEY = re.compile(r"(?:token|password|passwd|private.?key|credential|secret)", re.I)
ACTIVE_TASK_STATES = {TaskStatus.RUNNING, TaskStatus.CANCEL_REQUESTED}
ACTIVE_PUBLISH_STATES = {PublishStatus.CHECKING, PublishStatus.AUTHORIZED}
ACTIVE_PLAN_INTEGRATION_STATES = {
    PlanIntegrationStatus.COMPOSING,
}
ACTIVE_PLAN_PUBLISH_STATES = {PlanPublishStatus.CHECKING, PlanPublishStatus.AUTHORIZED}
ACTIVE_REMOTE_STATES = {RemoteDeliveryStatus.CHECKING, RemoteDeliveryStatus.AUTHORIZED}
ACTIVE_PR_STATES = {PullRequestStatus.AUTHORIZED}
MAX_CONFIG_BACKUP_BYTES = 1024 * 1024


class PilotOperationError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def application_identity(repository_root: Path, projects_root: Path) -> DeploymentIdentity:
    store = PilotStateStore(projects_root)
    existing = store.deployment()
    root = Path(repository_root).resolve()
    build_path = root / "BUILD.json"
    if build_path.is_file() and not build_path.is_symlink():
        try:
            build = DeploymentIdentity.from_dict(
                json.loads(build_path.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
            raise PilotOperationError(
                f"application_build_identity_invalid:{error}"
            ) from error
        if existing is not None and (
            build.deployment_id != existing.deployment_id
            or build.architecture_version != existing.architecture_version
        ):
            raise PilotOperationError("application_deployment_identity_mismatch")
        return build
    if existing is not None:
        return existing
    revision = "unknown"
    try:
        revision = _git("-C", str(root), "rev-parse", "HEAD").stdout.strip()
    except PilotOperationError:
        pass
    return DeploymentIdentity(
        1,
        "deployment-uninstalled",
        "24.0-pilot",
        revision[:64] or "unknown",
        24,
        "not-installed",
    )


def _agent_box_check(settings: Settings, probe: Callable[[str], BoxAvailability]) -> PilotCheck:
    """VIRTUOSO_AGENT_BOX: required must be buildable here (a FAIL, since no
    agent would start). off is the default and only reported (details.mode),
    so a host that has not opted in keeps its PASS."""
    if settings.agent_box != AGENT_BOX_REQUIRED:
        return PilotCheck(
            "agent_box",
            PilotCheckStatus.PASS,
            "VIRTUOSO_AGENT_BOX=off → ajan dosya sistemi ve ağ izolasyonu yok",
            {"mode": settings.agent_box},
        )
    availability = probe(AgentBoxPolicy.from_settings(settings).network)
    return PilotCheck(
        "agent_box",
        PilotCheckStatus.PASS if availability.available else PilotCheckStatus.FAIL,
        "Agents run in the agent box." if availability.available
        else "The agent box is required but cannot be built; no agent will start.",
        {"mode": settings.agent_box, "reason": availability.reason[:200]},
    )


def _skill_bundle_check(settings: Settings) -> PilotCheck:
    """VIRTUOSO_AGENT_SKILL_BUNDLE (ADR 0030): required must pass its
    preflight (FAIL: no agent would start); a bundle activated outside the
    journal is a WARN; off is only reported."""
    from .skill_bundle import SkillBundlePolicy

    report = SkillBundlePolicy.preflight_for(settings)
    if report["mode"] != "required":
        return PilotCheck("skill_bundle", PilotCheckStatus.PASS,
                          "Skill bundle off: agents receive no skills.", {"mode": report["mode"]})
    failed = [f"{item['check']}:{item['reason']}" for item in report["checks"] if not item["ok"]]
    if failed:
        status, message = PilotCheckStatus.FAIL, "The skill bundle is required but fails its preflight; no agent will start."
    elif report["warnings"]:
        status, message = PilotCheckStatus.WARN, "The active skill bundle was not activated through the journal."
    else:
        status, message = PilotCheckStatus.PASS, "The active skill bundle verifies."
    return PilotCheck("skill_bundle", status, message,
                      {"mode": "required", "failed": failed, "warnings": list(report["warnings"])})


def run_host_preflight(
    settings: Settings,
    *,
    minimum_free_gb: float = 5.0,
    hard_fail_free_gb: float = 1.0,
    expected_user: Optional[str] = None,
    git_executable: Optional[str] = None,
    probe_web_port: bool = False,
    web_service_running: bool = False,
    box_probe: Callable[[str], BoxAvailability] = box_available,
) -> HostPreflightReport:
    checks = []
    system = platform.system()
    checks.append(PilotCheck(
        "linux_platform",
        PilotCheckStatus.PASS if system == "Linux" else PilotCheckStatus.FAIL,
        "Linux pilot platform detected." if system == "Linux" else "The production pilot contract supports Linux only.",
        {"platform": system},
    ))
    supported_python = sys.version_info >= (3, 10)
    checks.append(PilotCheck(
        "python_version",
        PilotCheckStatus.PASS if supported_python else PilotCheckStatus.FAIL,
        "Python version is supported." if supported_python else "Python 3.10 or newer is required for the pilot.",
        {"version": platform.python_version(), "minimum": "3.10"},
    ))
    selected_git = git_executable if git_executable is not None else shutil.which("git")
    git_version = None
    if selected_git:
        try:
            git_version = _run((selected_git, "--version")).stdout.strip()[:100]
        except PilotOperationError:
            selected_git = None
    checks.append(PilotCheck(
        "git_executable",
        PilotCheckStatus.PASS if selected_git else PilotCheckStatus.FAIL,
        "Git executable is available." if selected_git else "Git executable is missing or unusable.",
        {"path": selected_git, "version": git_version},
    ))
    for name, path, needs_write in (
        ("repository_root", settings.repository_root, False),
        ("projects_root", settings.projects_root, True),
    ):
        target = Path(path)
        exists = target.is_dir()
        readable = exists and os.access(target, os.R_OK)
        writable = exists and os.access(target, os.W_OK)
        passed = readable and (writable or not needs_write)
        checks.append(PilotCheck(
            name,
            PilotCheckStatus.PASS if passed else PilotCheckStatus.FAIL,
            f"{name.replace('_', ' ').title()} is usable." if passed else f"{name.replace('_', ' ').title()} is unavailable or has insufficient permissions.",
            {"path": str(target), "exists": exists, "readable": readable, "writable": writable},
        ))
    disk_target = settings.projects_root if Path(settings.projects_root).exists() else Path(settings.projects_root).parent
    try:
        disk = shutil.disk_usage(disk_target)
        free_gb = disk.free / (1024 ** 3)
        disk_status = (
            PilotCheckStatus.FAIL if free_gb < hard_fail_free_gb
            else PilotCheckStatus.WARN if free_gb < minimum_free_gb
            else PilotCheckStatus.PASS
        )
        checks.append(PilotCheck(
            "disk_space", disk_status,
            "Disk free space meets the pilot recommendation." if disk_status == PilotCheckStatus.PASS else "Disk free space is below the configured pilot threshold.",
            {"free_bytes": disk.free, "recommended_free_gb": minimum_free_gb, "hard_fail_free_gb": hard_fail_free_gb},
        ))
        stat = os.statvfs(disk_target)
        free_inodes = stat.f_favail
        inode_status = PilotCheckStatus.WARN if stat.f_files and free_inodes / stat.f_files < 0.05 else PilotCheckStatus.PASS
        checks.append(PilotCheck(
            "inode_availability", inode_status,
            "Filesystem inode availability was inspected.",
            {"free": free_inodes, "total": stat.f_files},
        ))
    except OSError as error:
        checks.append(PilotCheck("disk_space", PilotCheckStatus.FAIL, "Disk capacity could not be inspected.", {"error": str(error)[:200]}))
    fs_type = _filesystem_type(disk_target)
    weak = fs_type in {"nfs", "nfs4", "cifs", "smbfs", "sshfs"}
    checks.append(PilotCheck(
        "filesystem_semantics",
        PilotCheckStatus.FAIL if weak else PilotCheckStatus.PASS if fs_type else PilotCheckStatus.WARN,
        "A weak/network filesystem is outside the pilot contract." if weak else "Filesystem type inspected." if fs_type else "Filesystem type could not be established; operator verification is required.",
        {"filesystem_type": fs_type or "unknown", "detection": "best_effort"},
    ))
    config_report = validate_pilot_configuration(settings)
    checks.append(PilotCheck(
        "configuration",
        config_report.status,
        "Pilot configuration passed structural checks." if config_report.status == PilotCheckStatus.PASS else "Pilot configuration requires attention.",
        {"status": config_report.status.value},
    ))
    try:
        registry = AgentRegistry.from_file(settings.agent_config)
        agents = []
        unavailable = []
        for definition in registry.definitions():
            capability, runtime = registry.inspect(definition.key)
            mutation_required = requires_workspace_mutation(definition.capabilities)
            workspace_write_ready = bool(
                not mutation_required or capability.workspace_write_supported
            )
            available = bool(
                capability.available
                and capability.supported
                and workspace_write_ready
            )
            if not available:
                unavailable.append(definition.key)
            agents.append({
                "key": definition.key,
                "configured_executable": definition.executable,
                "resolved_executable": capability.executable,
                "version": capability.version,
                "available": available,
                "workspace_write_supported": capability.workspace_write_supported,
                "workspace_write_required": mutation_required,
                "provisioning_mode": definition.provisioning_mode,
                "reason": (
                    capability.reason
                    or (
                        "bounded non-interactive workspace write is unsupported"
                        if not workspace_write_ready
                        else None
                    )
                ),
                "runtime_requirements": [
                    {
                        "name": item.name,
                        "available": item.available,
                        "executable": item.executable,
                        "version": item.version,
                        "supported": item.supported,
                        "reason": item.reason,
                    }
                    for item in runtime
                ],
            })
        checks.append(PilotCheck(
            "agent_executables",
            PilotCheckStatus.FAIL if unavailable else PilotCheckStatus.PASS,
            "Enabled agent executables and runtimes passed version probes."
            if not unavailable
            else "One or more enabled agents failed executable or runtime probes.",
            {
                "enabled_count": len(registry.definitions()),
                "unavailable": unavailable[:20],
                "agents": agents[:20],
            },
        ))
    except (OSError, ValueError) as error:
        checks.append(PilotCheck("agent_executables", PilotCheckStatus.FAIL, "Agent configuration is unreadable.", {"error": str(error)[:200]}))
    current_user = pwd.getpwuid(os.geteuid()).pw_name
    user_ok = expected_user is None or current_user == expected_user
    checks.append(PilotCheck(
        "service_user",
        PilotCheckStatus.PASS if user_ok and current_user != "root" else PilotCheckStatus.WARN,
        "Dedicated non-root service user detected." if user_ok and current_user != "root" else "Verify the dedicated non-root service user before pilot start.",
        {"current_user": current_user, "expected_user": expected_user},
    ))
    checks.append(_agent_box_check(settings, box_probe))
    checks.append(_skill_bundle_check(settings))
    remote_safe = not settings.remote_delivery_enabled and not settings.github_pr_enabled
    checks.append(PilotCheck(
        "remote_disabled_first",
        PilotCheckStatus.PASS if remote_safe else PilotCheckStatus.WARN,
        "Remote delivery and PR creation are disabled." if remote_safe else "Remote capability is enabled and requires the separate enablement checklist.",
        {"remote_delivery_enabled": settings.remote_delivery_enabled, "github_pr_enabled": settings.github_pr_enabled},
    ))
    port_available = True
    port_error = None
    if settings.web_bind == "unix":
        checks.append(PilotCheck(
            "web_bind_port",
            PilotCheckStatus.PASS,
            "Web control is served on a peer-checked Unix socket; no TCP port is opened.",
            {
                "bind": "unix",
                "socket": str(settings.web_socket_path),
                "allowed_peer_uid_count": len(settings.web_allowed_peer_uids),
                "service_running": web_service_running,
            },
        ))
        return HostPreflightReport.create(utc_now(), system, checks)
    if probe_web_port:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind((settings.web_host, settings.web_port))
        except OSError as error:
            port_available = False
            port_error = str(error)[:160]
    port_expected_in_use = bool(
        probe_web_port and not port_available and web_service_running
    )
    checks.append(PilotCheck(
        "web_bind_port",
        PilotCheckStatus.PASS
        if port_available or port_expected_in_use
        else PilotCheckStatus.WARN,
        "Configured Web bind/port is syntactically valid and available."
        if probe_web_port and port_available
        else "Configured Web bind/port is in use by the already-running service."
        if port_expected_in_use
        else "Configured Web bind/port is already in use or cannot be probed."
        if probe_web_port
        else "Configured Web bind/port is syntactically valid; availability probe was not requested.",
        {
            "host": settings.web_host,
            "port": settings.web_port,
            "availability_probe_performed": probe_web_port,
            "available": port_available if probe_web_port else None,
            "service_running": web_service_running,
            "expected_in_use": port_expected_in_use,
            "error": port_error,
        },
    ))
    return HostPreflightReport.create(utc_now(), system, checks)


def parse_env_file(path: Path) -> dict[str, str]:
    result = {}
    for line_number, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            raise ValueError(f"env_line_invalid:{line_number}")
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or key in result:
            raise ValueError(f"env_key_invalid_or_duplicate:{line_number}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'\"', "'"}:
            value = value[1:-1]
        result[key] = value
    return result


def agent_policy_baseline_check(settings: Settings) -> PilotCheck:
    """The agent policy baseline and deployment profile as one pilot check (ADR 0032)."""
    if settings.agent_policy_baseline == "pilot":
        status = PilotCheckStatus.PASS
        message = "Pilot agent policy baseline is configured."
    elif settings.deployment_profile == "desktop":
        # The desktop installer sets both values on purpose (ADR 0032).
        status = PilotCheckStatus.WARN
        message = "Desktop install uses the desktop agent policy baseline (ADR 0032)."
    else:
        status = PilotCheckStatus.FAIL
        message = "Pilot deployments must use VIRTUOSO_AGENT_POLICY_BASELINE=pilot."
    return PilotCheck(
        "agent_policy_baseline",
        status,
        message,
        {
            "agent_policy_baseline": settings.agent_policy_baseline,
            "deployment_profile": settings.deployment_profile,
        },
    )


def validate_pilot_configuration(settings: Settings) -> ConfigValidationReport:
    checks = []
    required = {
        "agent_config": settings.agent_config,
        "authorization_config": settings.authorization_config,
        "validation_config": settings.validation_config,
        "retention_config": settings.retention_config,
        "analyzer_config": settings.analyzer_config,
        "reviewer_config": settings.reviewer_config,
        "planner_config": settings.planner_config,
    }
    missing = sorted(name for name, value in required.items() if value is None or not Path(value).is_file())
    checks.append(PilotCheck(
        "required_config_files",
        PilotCheckStatus.FAIL if missing else PilotCheckStatus.PASS,
        "Required pilot configuration files exist." if not missing else "Required pilot configuration files are missing.",
        {"missing": missing},
    ))
    try:
        AgentRegistry.from_file(settings.agent_config)
        checks.append(PilotCheck("agent_configuration", PilotCheckStatus.PASS, "Agent configuration schema is valid.", {}))
    except (OSError, ValueError) as error:
        checks.append(PilotCheck("agent_configuration", PilotCheckStatus.FAIL, "Agent configuration is invalid.", {"error": str(error)[:200]}))
    checks.append(agent_policy_baseline_check(settings))
    release_local_agent_config = default_agent_config_path().resolve()
    compatibility, _ = inspect_agent_policy_compatibility(
        settings.agent_config,
        release_policy_path=(
            release_local_agent_config
            if Path(settings.agent_config).resolve() == release_local_agent_config
            else None
        ),
    )
    checks.append(PilotCheck(
        "agent_policy_compatibility",
        PilotCheckStatus.PASS if compatibility.compatible else PilotCheckStatus.FAIL,
        (
            "Operator agent policy is within the immutable release security baseline."
            if compatibility.compatible
            else "Operator agent policy exceeds or conflicts with the immutable release security baseline."
        ),
        compatibility.to_dict(),
    ))
    typed_configs = (
        ("validation_configuration", ValidationProfile.from_file, settings.validation_config),
        ("retention_configuration", load_retention_policy, settings.retention_config),
        ("analyzer_configuration", AnalyzerRegistry.from_file, settings.analyzer_config),
        ("reviewer_configuration", ReviewerRegistry.from_file, settings.reviewer_config),
        ("planner_configuration", PlannerRegistry.from_file, settings.planner_config),
    )
    for name, loader, path in typed_configs:
        try:
            if path is None:
                raise ValueError("configuration_path_required")
            loader(path)
            checks.append(PilotCheck(name, PilotCheckStatus.PASS, f"{name.replace('_', ' ').title()} schema is valid.", {}))
        except (OSError, ValueError) as error:
            checks.append(PilotCheck(name, PilotCheckStatus.FAIL, f"{name.replace('_', ' ').title()} is invalid.", {"error": str(error)[:200]}))
    try:
        if settings.authorization_config is None:
            raise ValueError("production_authorization_config_required")
        policy = load_authorization_policy(settings.authorization_config)
        checks.append(PilotCheck("authorization_configuration", PilotCheckStatus.PASS, "Authorization configuration is valid.", {"policy_id": policy.policy_id}))
    except (OSError, ValueError) as error:
        checks.append(PilotCheck("authorization_configuration", PilotCheckStatus.FAIL, "Authorization configuration is invalid.", {"error": str(error)[:200]}))
    safe = (
        settings.max_parallel_tasks == 1
        and not settings.remote_delivery_enabled
        and not settings.github_pr_enabled
        and not settings.allow_external_web
        and settings.review_mode == "operator"
    )
    checks.append(PilotCheck(
        "safe_defaults",
        PilotCheckStatus.PASS if safe else PilotCheckStatus.WARN,
        "Disabled-first pilot defaults are preserved." if safe else "One or more recommended initial pilot defaults were changed.",
        {
            "max_parallel_tasks": settings.max_parallel_tasks,
            "remote_delivery_enabled": settings.remote_delivery_enabled,
            "github_pr_enabled": settings.github_pr_enabled,
            "external_web_enabled": settings.allow_external_web,
            "review_mode": settings.review_mode,
        },
    ))
    stop_timeout_seconds = 45.0
    shutdown_budget_seconds = (
        settings.supervisor_drain_seconds
        + settings.cancel_grace_seconds
        + 7.0
    )
    shutdown_budget_ok = shutdown_budget_seconds < stop_timeout_seconds
    checks.append(PilotCheck(
        "graceful_shutdown_budget",
        PilotCheckStatus.PASS if shutdown_budget_ok else PilotCheckStatus.FAIL,
        "Configured drain and cancellation bounds fit inside systemd TimeoutStopSec."
        if shutdown_budget_ok
        else "Configured drain and cancellation bounds exceed the pilot systemd stop timeout.",
        {
            "supervisor_drain_seconds": settings.supervisor_drain_seconds,
            "cancel_grace_seconds": settings.cancel_grace_seconds,
            "launcher_overhead_seconds": 7.0,
            "systemd_timeout_stop_seconds": stop_timeout_seconds,
        },
    ))
    auth_example, auth_example_reason = _authorization_example_state(settings)
    checks.append(PilotCheck(
        "example_configuration",
        PilotCheckStatus.WARN if auth_example else PilotCheckStatus.PASS,
        "Example/default authorization configuration is still selected." if auth_example else "A non-example authorization configuration is selected.",
        {
            "example_authorization": auth_example,
            "detection": auth_example_reason,
            "active_path": str(settings.authorization_config)
            if settings.authorization_config else None,
        },
    ))
    policy_issues = []
    root = Path(settings.projects_root)
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith(".") or not (child / ".ai").is_dir():
                continue
            try:
                store = ProjectPolicyStore(_read_only_project(root, child.name))
                _, issues = store.policies()
                store.current_activation()
                policy_issues.extend(str(item[0]) for item in issues)
            except (OSError, ValueError) as error:
                policy_issues.append(f"{child.name}:{str(error)[:160]}")
    checks.append(PilotCheck(
        "project_policy_state",
        PilotCheckStatus.FAIL if policy_issues else PilotCheckStatus.PASS,
        "Project policy records are readable." if not policy_issues else "A project policy record or current pointer is invalid.",
        {"issue_count": len(policy_issues), "issues": policy_issues[:20]},
    ))
    return ConfigValidationReport.create(utc_now(), checks)


def _authorization_example_state(settings: Settings) -> Tuple[bool, str]:
    """Distinguish a template from a customized active policy without name heuristics."""
    if settings.authorization_config is None:
        return True, "missing"
    active = Path(settings.authorization_config)
    if ".example." in active.name or active.name.endswith(".example.json"):
        return True, "example_filename"
    reference = Path(settings.repository_root) / "config" / "authorization.pilot.example.json"
    try:
        active_payload = json.loads(active.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # Schema/read errors are reported by the authoritative authorization check.
        return False, "active_content_unavailable"
    try:
        reference_payload = json.loads(reference.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # Without the installed reference, production readiness cannot prove that
        # the active file differs from the example.
        return True, "reference_content_unavailable"
    canonical = lambda value: json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    if canonical(active_payload) == canonical(reference_payload):
        return True, "example_content"
    return False, "customized_active_content"


def settings_from_env_file(path: Path) -> Settings:
    values = dict(os.environ)
    values.update(parse_env_file(path))
    return Settings.from_environment(values)


class PilotBackupManager:
    """Creates transparent quiescent backups and restores only to empty roots."""

    def __init__(self, *, projects_root: Path, repository_root: Optional[Path] = None) -> None:
        self.projects_root = Path(projects_root).resolve()
        self.repository_root = Path(repository_root or Path.cwd()).resolve()
        self.state = PilotStateStore(self.projects_root)

    def create_backup(
        self,
        destination: Path,
        *,
        projects: Optional[Sequence[str]] = None,
        config_paths: Sequence[Path] = (),
    ) -> Path:
        maintenance = self.state.maintenance()
        if maintenance is None or not maintenance.enabled:
            raise PilotOperationError("backup_requires_maintenance_mode")
        runtime_state = str(RuntimeStore(self.projects_root).read_health().get("state") or "offline")
        if runtime_state in {"active", "standby", "draining"}:
            raise PilotOperationError("backup_requires_service_stopped_after_maintenance")
        selected = self._selected_projects(projects)
        for name in selected:
            self._require_quiescent(name)
        raw_destination = Path(destination)
        if _path_has_symlink(raw_destination):
            raise PilotOperationError("backup_destination_symlink_rejected")
        destination = raw_destination.resolve()
        destination.mkdir(parents=True, exist_ok=True)
        backup_id = f"backup_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:12]}"
        final = destination / backup_id
        temporary = destination / f".{backup_id}.incomplete"
        if final.exists() or temporary.exists():
            raise PilotOperationError("backup_destination_collision")
        temporary.mkdir(mode=0o700)
        (temporary / "repositories").mkdir()
        (temporary / "projects").mkdir()
        repositories = []
        metadata = []
        configs = []
        warnings = ["checksums_provide_integrity_not_authenticity", "credential_material_excluded"]
        if not config_paths:
            warnings.append("configuration_files_not_included_preserve_separately")
        try:
            for name in selected:
                project_path = (self.projects_root / name).resolve()
                bundle_rel = f"repositories/{name}.bundle"
                bundle = temporary / bundle_rel
                _git("-C", str(project_path), "bundle", "create", str(bundle), "--all")
                _git("-C", str(project_path), "bundle", "verify", str(bundle))
                repositories.append({"project": name, "strategy": "git_bundle_all_refs", "path": bundle_rel})
                state_source = self.projects_root / ".virtuoso" / "projects" / name
                state_kind = "runtime_state"
                if not state_source.is_dir():
                    state_source = project_path / ".ai"
                    state_kind = "legacy_runtime_state"
                state_target = temporary / "projects" / name / "state"
                count, total = _copy_tree_safely(state_source, state_target)
                metadata.append({
                    "project": name,
                    "path": f"projects/{name}/state",
                    "kind": state_kind,
                    "file_count": count,
                    "bytes": total,
                })
            for source in config_paths:
                source = Path(source).resolve()
                if not source.is_file() or source.is_symlink() or source.stat().st_size > MAX_CONFIG_BACKUP_BYTES:
                    raise PilotOperationError("config_backup_source_invalid")
                raw = json.loads(source.read_text(encoding="utf-8"))
                rendered_config = json.dumps(raw, ensure_ascii=False, sort_keys=True)
                redacted_config = ConservativeContextRedactor().redact_text(
                    rendered_config, max_chars=max(1, len(rendered_config))
                )
                if _contains_secret_key(raw) or redacted_config != rendered_config:
                    raise PilotOperationError("config_backup_contains_secret_key")
                relative = f"config/{len(configs):02d}-{source.name}"
                target = temporary / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target, follow_symlinks=False)
                configs.append({"source_name": source.name, "path": relative, "sanitized": True})
            checksums = {}
            for path in _regular_files(temporary):
                relative = path.relative_to(temporary).as_posix()
                checksums[relative] = sha256_file(path)
            identity = application_identity(self.repository_root, self.projects_root)
            manifest = BackupManifest.create(
                backup_id=backup_id,
                created_at=utc_now(),
                application_version=identity.application_version,
                build_revision=identity.build_revision,
                deployment_id=identity.deployment_id,
                projects=tuple(selected),
                repositories=tuple(repositories),
                ai_metadata=tuple(metadata),
                config_metadata=tuple(configs),
                checksums=checksums,
                warnings=tuple(warnings),
            )
            (temporary / "manifest.json").write_text(
                json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(temporary, final)
            return final
        except Exception:
            # The .incomplete suffix is intentionally preserved for operator inspection.
            raise

    def verify_backup(self, backup: Path, *, record: bool = True) -> BackupVerificationRecord:
        root = _safe_existing_directory(backup)
        manifest = BackupManifest.from_dict(json.loads((root / "manifest.json").read_text(encoding="utf-8")))
        expected = set(manifest.checksums)
        actual = {
            path.relative_to(root).as_posix()
            for path in _regular_files(root)
            if path.name != "manifest.json"
        }
        if actual != expected:
            raise PilotOperationError("backup_file_set_mismatch")
        for relative, checksum in manifest.checksums.items():
            path = _contained_manifest_path(root, relative)
            if not path.is_file() or path.is_symlink() or sha256_file(path) != checksum:
                raise PilotOperationError(f"backup_checksum_mismatch:{relative}")
        for item in manifest.repositories:
            with tempfile.TemporaryDirectory(prefix="virtuoso-bundle-verify-") as verify_root:
                _git("init", "--bare", verify_root)
                _git("-C", verify_root, "bundle", "verify", str(_contained_manifest_path(root, item["path"])))
        verification = BackupVerificationRecord(
            1, manifest.backup_id, utc_now(), None, "verified",
            manifest.manifest_fingerprint, f"backup_verification_{uuid.uuid4().hex}",
        )
        if record:
            self.state.record_verification(verification)
        return verification

    def restore_backup(
        self,
        backup: Path,
        destination: Path,
        *,
        projects: Optional[Sequence[str]] = None,
        record: bool = True,
    ) -> BackupVerificationRecord:
        root = _safe_existing_directory(backup)
        verified = self.verify_backup(root, record=False)
        manifest = BackupManifest.from_dict(json.loads((root / "manifest.json").read_text(encoding="utf-8")))
        selected = tuple(projects or manifest.projects)
        if any(name not in manifest.projects or not PROJECT_NAME.fullmatch(name) for name in selected):
            raise PilotOperationError("restore_project_selection_invalid")
        raw_target = Path(destination)
        if _path_has_symlink(raw_target):
            raise PilotOperationError("restore_destination_symlink_rejected")
        target_root = raw_target.resolve()
        if target_root.exists() and any(target_root.iterdir()):
            raise PilotOperationError("restore_destination_must_be_empty")
        target_root.mkdir(parents=True, exist_ok=True)
        for name in selected:
            repo = next(item for item in manifest.repositories if item["project"] == name)
            project_target = target_root / name
            _git("clone", str(_contained_manifest_path(root, repo["path"])), str(project_target), protocols=("file",))
            _git("-C", str(project_target), "fsck", "--full")
            metadata = next(
                item for item in manifest.ai_metadata if item["project"] == name
            )
            source_state = _contained_manifest_path(root, metadata["path"])
            state_target = target_root / ".virtuoso" / "projects" / name
            _copy_tree_safely(source_state, state_target)
            for relative, checksum in manifest.checksums.items():
                prefix = f"{metadata['path']}/"
                if relative.startswith(prefix):
                    restored = state_target / relative[len(prefix):]
                    if sha256_file(restored) != checksum:
                        raise PilotOperationError("restored_metadata_checksum_mismatch")
            _verify_restored_project(target_root, name)
        verification = BackupVerificationRecord(
            1, manifest.backup_id, verified.verified_at, utc_now(), "restore_verified",
            manifest.manifest_fingerprint, f"backup_verification_{uuid.uuid4().hex}",
        )
        if record:
            self.state.record_verification(verification)
        return verification

    def _selected_projects(self, requested: Optional[Sequence[str]]) -> tuple[str, ...]:
        if requested is None:
            requested = [
                item.name for item in self.projects_root.iterdir()
                if item.is_dir() and not item.name.startswith(".")
                and (
                    (self.projects_root / ".virtuoso" / "projects" / item.name).is_dir()
                    or (item / ".ai").is_dir()
                )
            ]
        selected = tuple(sorted(set(requested)))
        if not selected:
            raise PilotOperationError("backup_project_selection_empty")
        for name in selected:
            path = self.projects_root / name
            state = self.projects_root / ".virtuoso" / "projects" / name
            legacy = path / ".ai"
            if not PROJECT_NAME.fullmatch(name) or path.is_symlink() or not (path / ".git").exists() or (not state.is_dir() and not legacy.is_dir()) or state.is_symlink() or legacy.is_symlink():
                raise PilotOperationError(f"backup_project_invalid:{name}")
        return selected

    def _require_quiescent(self, name: str) -> None:
        project = _read_only_project(self.projects_root, name)
        tasks, task_issues = TaskStore(project).scan_tasks()
        if task_issues or any(item.state.status in ACTIVE_TASK_STATES for item in tasks):
            raise PilotOperationError(f"backup_project_not_quiescent:{name}:tasks")
        publishes, publish_issues = PublishStore(project).scan_all()
        if publish_issues or any(item.status in ACTIVE_PUBLISH_STATES for item in publishes):
            raise PilotOperationError(f"backup_project_not_quiescent:{name}:publish")
        operations, operation_issues = FilesystemOperationJournal(project).scan()
        if operation_issues or any(item.status == "started" for item in operations):
            raise PilotOperationError(f"backup_project_not_quiescent:{name}:journal")
        plans = PlanStore(project)
        goals, goal_issues = plans.scan_goals()
        if goal_issues or plans.scan_issues():
            raise PilotOperationError(f"backup_project_not_quiescent:{name}:planning_records")
        for goal in goals:
            integrations, issues = plans.integrations(goal.goal_id)
            plan_publishes, publish_scan_issues = plans.publishes(goal.goal_id)
            if issues or publish_scan_issues or any(item.status in ACTIVE_PLAN_INTEGRATION_STATES for item in integrations) or any(item.status in ACTIVE_PLAN_PUBLISH_STATES for item in plan_publishes):
                raise PilotOperationError(f"backup_project_not_quiescent:{name}:planning")
        remote = RemoteDeliveryStore(project)
        deliveries, delivery_issues = remote.deliveries()
        prs, pr_issues = remote.pull_requests()
        if delivery_issues or pr_issues or any(item.status in ACTIVE_REMOTE_STATES for item in deliveries) or any(item.status in ACTIVE_PR_STATES for item in prs):
            raise PilotOperationError(f"backup_project_not_quiescent:{name}:remote")
        workspaces, workspace_issues = WorkspaceStore(project).scan()
        if workspace_issues:
            raise PilotOperationError(f"backup_project_not_quiescent:{name}:workspace_records")
        for workspace in workspaces:
            if workspace.path and Path(workspace.path).is_dir() and _git_dirty(Path(workspace.path)):
                raise PilotOperationError(f"backup_dirty_authoritative_workspace:{name}")
        if _git_dirty(project.project_path):
            raise PilotOperationError(f"backup_dirty_canonical_repository:{name}")


def _git(*arguments: str, protocols: Sequence[str] = DEFAULT_PROTOCOLS) -> subprocess.CompletedProcess:
    """A hardened git (virtuoso/git_command.py); failures as PilotOperationError."""
    try:
        return run_git_subprocess(arguments, protocols=protocols)
    except GitConfigRefused as error:
        raise PilotOperationError(f"command_failed:git:{error.code}") from error
    except (OSError, subprocess.SubprocessError) as error:
        detail = getattr(error, "stderr", None) or str(error)
        raise PilotOperationError(f"command_failed:git:{str(detail)[:300]}") from error


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            list(argv), check=True, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=120, shell=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        detail = getattr(error, "stderr", None) or str(error)
        raise PilotOperationError(f"command_failed:{Path(argv[0]).name}:{str(detail)[:300]}") from error


def _git_dirty(path: Path, *, exclude_ai: bool = False) -> bool:
    arguments = ["-C", str(path), "status", "--porcelain", "--untracked-files=all", "--", "."]
    if exclude_ai:
        arguments.append(":(exclude).ai")
    return bool(_git(*arguments).stdout.strip())


def _filesystem_type(path: Path) -> Optional[str]:
    try:
        resolved = Path(path).resolve()
        candidates = []
        for raw in Path("/proc/mounts").read_text(encoding="utf-8").splitlines():
            fields = raw.split()
            if len(fields) < 3:
                continue
            mount = Path(fields[1].replace("\\040", " ")).resolve()
            try:
                resolved.relative_to(mount)
                candidates.append((len(mount.parts), fields[2].lower()))
            except ValueError:
                continue
        return max(candidates)[1] if candidates else None
    except (OSError, ValueError):
        return None


def _copy_tree_safely(source: Path, target: Path) -> tuple[int, int]:
    source = Path(source).resolve()
    if not source.is_dir():
        raise PilotOperationError("backup_source_directory_missing")
    count = 0
    total = 0
    target.mkdir(parents=True, exist_ok=True)
    for directory, names, files in os.walk(source, topdown=True, followlinks=False):
        current = Path(directory)
        names[:] = sorted(name for name in names if name != "locks")
        for name in names:
            if (current / name).is_symlink():
                raise PilotOperationError("backup_symlink_rejected")
        relative_dir = current.relative_to(source)
        (target / relative_dir).mkdir(parents=True, exist_ok=True)
        for name in sorted(files):
            path = current / name
            if path.is_symlink():
                raise PilotOperationError("backup_symlink_rejected")
            if name.endswith(".tmp") or name.endswith(".lock"):
                continue
            relative = path.relative_to(source)
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination, follow_symlinks=False)
            count += 1
            total += path.stat().st_size
    return count, total


def _regular_files(root: Path) -> list[Path]:
    values = []
    for directory, names, files in os.walk(root, topdown=True, followlinks=False):
        current = Path(directory)
        for name in names:
            if (current / name).is_symlink():
                raise PilotOperationError("backup_symlink_rejected")
        for name in files:
            path = current / name
            if path.is_symlink() or not path.is_file():
                raise PilotOperationError("backup_non_regular_file_rejected")
            values.append(path)
    return sorted(values)


def _safe_existing_directory(path: Path) -> Path:
    value = Path(path)
    if value.is_symlink() or not value.is_dir() or value.name.endswith(".incomplete"):
        raise PilotOperationError("backup_directory_invalid")
    return value.resolve()


def _contained_manifest_path(root: Path, relative: str) -> Path:
    if not isinstance(relative, str) or relative.startswith("/") or ".." in relative.split("/"):
        raise PilotOperationError("manifest_path_invalid")
    path = root.joinpath(*relative.split("/"))
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError as error:
        raise PilotOperationError("manifest_path_escape") from error
    return path


def _contains_secret_key(value) -> bool:
    if isinstance(value, dict):
        return any(SECRET_KEY.search(str(key)) or _contains_secret_key(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_contains_secret_key(item) for item in value)
    return False


def _path_has_symlink(path: Path) -> bool:
    current = Path(path).absolute()
    while True:
        if current.exists() and current.is_symlink():
            return True
        if current.parent == current:
            return False
        current = current.parent


def _verify_restored_project(root: Path, name: str) -> None:
    project = _read_only_project(root, name)
    tasks, task_issues = TaskStore(project).scan_tasks()
    _, workspace_issues = WorkspaceStore(project).scan()
    plan_issues = PlanStore(project).scan_issues()
    _, policy_issues = ProjectPolicyStore(project).policies()
    try:
        ProjectPolicyStore(project).current_activation()
    except (OSError, ValueError) as error:
        policy_issues.append((project.ai_dir / "policy" / "current.json", "policy_current", str(error)))
    if task_issues or workspace_issues or plan_issues or policy_issues:
        raise PilotOperationError("restored_record_scan_failed")
    if any(item.state.status in ACTIVE_TASK_STATES for item in tasks):
        raise PilotOperationError("restored_backup_contains_running_task")
    # A bounded audit-log read proves observability data is readable without replaying it.
    log_path = project.log_path
    if log_path.is_file():
        for line in log_path.read_text(encoding="utf-8").splitlines()[:1000]:
            if line.strip() and not isinstance(json.loads(line), dict):
                raise PilotOperationError("restored_event_log_invalid")


def _read_only_project(root: Path, name: str):
    base = Path(root).resolve()
    if not PROJECT_NAME.fullmatch(name):
        raise PilotOperationError("project_name_invalid")
    path = (base / name).resolve()
    try:
        path.relative_to(base)
    except ValueError as error:
        raise PilotOperationError("project_path_escape") from error
    state_dir = base / ".virtuoso" / "projects" / name
    ai_dir = state_dir if state_dir.is_dir() else path / ".ai"
    return SimpleNamespace(
        project_path=path,
        project_name=name,
        state_dir=ai_dir,
        ai_dir=ai_dir,
        tasks_dir=ai_dir / "tasks",
        log_path=ai_dir / "log.jsonl",
    )
