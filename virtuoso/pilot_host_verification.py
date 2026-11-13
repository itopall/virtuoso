"""Read-only verification of an installed controlled-pilot host."""

from __future__ import annotations

import ast
import json
import os
import grp
import http.client
import pwd
import re
import socket
import stat
import subprocess
import urllib.request
from pathlib import Path
from typing import Callable, Mapping, Optional

from virtuoso.agents.capabilities import requires_workspace_mutation
from virtuoso.agents.policy import inspect_agent_policy_compatibility
from virtuoso.core.pilot import (
    DeploymentIdentity,
    HostPreflightReport,
    PilotCheck,
    PilotCheckStatus,
)
from virtuoso.core.validation import ValidationProfile
from virtuoso.pilot_operations import utc_now, validate_pilot_configuration
from virtuoso.storage.locking import process_is_alive
from virtuoso.storage.pilot_release_store import PilotReleaseStore
from virtuoso.storage.pilot_store import PilotStateStore
from virtuoso.storage.runtime import RuntimeStore


_LEGACY_RUNTIME_ROOTS = frozenset({
    "assets", "cleanup", "decisions", "goals", "locks", "operations",
    "outbox", "policy", "remote-delivery", "tasks",
})
_LEGACY_RUNTIME_FILES = frozenset({
    ".ai/audit.jsonl", ".ai/handoff.md", ".ai/log.jsonl", ".ai/meta.json",
})


def _check(name, passed, summary, details, *, warning=False):
    return PilotCheck(
        name,
        PilotCheckStatus.PASS if passed else (
            PilotCheckStatus.WARN if warning else PilotCheckStatus.FAIL
        ),
        summary,
        details,
    )


def _service_snapshot(unit: str) -> Mapping[str, object]:
    try:
        result = subprocess.run(
            (
                "systemctl",
                "show",
                unit,
                "--property=ActiveState,SubState,Result,MainPID,ControlGroup",
            ),
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return {"state": "unknown", "error": str(error)[:200], "pids": []}
    properties = {}
    for line in result.stdout.splitlines():
        name, separator, value = line.partition("=")
        if separator:
            properties[name] = value
    active = properties.get("ActiveState", "")
    sub = properties.get("SubState", "")
    service_result = properties.get("Result", "")
    raw_pid = properties.get("MainPID", "")
    control_group = properties.get("ControlGroup", "")
    try:
        main_pid = int(raw_pid)
    except ValueError:
        main_pid = 0
    pids = []
    if control_group and Path("/proc").is_dir():
        for child in Path("/proc").iterdir():
            if not child.name.isdigit():
                continue
            try:
                groups = (child / "cgroup").read_text(encoding="utf-8")
            except OSError:
                continue
            if control_group in groups:
                pids.append(int(child.name))
    return {
        "state": active or "unknown",
        "sub_state": sub or "unknown",
        "result": service_result or "unknown",
        "main_pid": main_pid,
        "control_group": control_group or None,
        "pids": sorted(pids),
        "error": (result.stderr or "")[:200] or None,
    }


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._unix_path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._unix_path)


def _http_probe(url: str) -> Mapping[str, object]:
    if url.startswith("http+unix://"):
        connection = _UnixHTTPConnection(url[len("http+unix://"):], 3)
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
            return {"ok": response.status == 200, "status": response.status}
        except Exception as error:  # bounded operator diagnostic
            return {"ok": False, "error": str(error)[:200]}
        finally:
            connection.close()
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return {"ok": response.status == 200, "status": response.status}
    except Exception as error:  # bounded operator diagnostic
        return {"ok": False, "error": str(error)[:200]}


def _mode_allows(path: Path, uid: int, gid: int, *, write=False, execute=False):
    metadata = path.stat()
    mode = stat.S_IMODE(metadata.st_mode)
    shift = 6 if metadata.st_uid == uid else 3 if metadata.st_gid == gid else 0
    required = stat.S_IWUSR if write and shift == 6 else 0
    required |= stat.S_IWGRP if write and shift == 3 else 0
    required |= stat.S_IWOTH if write and shift == 0 else 0
    required |= stat.S_IXUSR if execute and shift == 6 else 0
    required |= stat.S_IXGRP if execute and shift == 3 else 0
    required |= stat.S_IXOTH if execute and shift == 0 else 0
    read_bit = (stat.S_IRUSR, stat.S_IRGRP, stat.S_IROTH)[{6: 0, 3: 1, 0: 2}[shift]]
    return bool(mode & read_bit) and (not required or mode & required == required)


def _known_legacy_runtime_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    if normalized in _LEGACY_RUNTIME_FILES:
        return True
    if not normalized.startswith(".ai/"):
        return False
    relative = normalized[4:]
    root = relative.split("/", 1)[0]
    return root in _LEGACY_RUNTIME_ROOTS or bool(
        re.fullmatch(r"\.[^/]+\.tmp", relative)
    )


def canonical_repository_runtime_hygiene(projects_root: Path) -> PilotCheck:
    """Classify canonical dirtiness without mutating or hiding user changes."""
    projects = Path(projects_root)
    known = []
    unrelated = []
    failures = []
    if not projects.is_dir():
        return PilotCheck(
            "canonical_repository_runtime_hygiene",
            PilotCheckStatus.FAIL,
            "Projects root is unavailable for canonical Git hygiene inspection.",
            {"projects_root": str(projects), "known_runtime_paths": []},
        )
    for repository in sorted(projects.iterdir()):
        if repository.name.startswith(".") or not (repository / ".git").exists():
            continue
        try:
            result = subprocess.run(
                (
                    "git", "-C", str(repository), "status", "--porcelain=v1",
                    "-z", "--untracked-files=all",
                ),
                check=False,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            failures.append({"project": repository.name, "error": str(error)[:200]})
            continue
        if result.returncode != 0:
            failures.append({
                "project": repository.name,
                "error": (result.stderr or "git_status_failed")[:200],
            })
            continue
        entries = [item for item in result.stdout.split("\0") if item]
        index = 0
        while index < len(entries):
            entry = entries[index]
            status = entry[:2]
            path = entry[3:] if len(entry) > 3 else ""
            if "R" in status or "C" in status:
                index += 1
                if index < len(entries):
                    path = entries[index]
            record = {"project": repository.name, "status": status, "path": path}
            (known if _known_legacy_runtime_path(path) else unrelated).append(record)
            index += 1
    details = {
        "projects_root": str(projects),
        "known_runtime_paths": known[:100],
        "unrelated_paths": unrelated[:100],
        "inspection_failures": failures[:20],
    }
    if known or failures:
        return PilotCheck(
            "canonical_repository_runtime_hygiene",
            PilotCheckStatus.FAIL,
            "Known Virtuoso runtime paths dirty a canonical repository."
            if known else "Canonical repository hygiene could not be inspected.",
            details,
        )
    if unrelated:
        return PilotCheck(
            "canonical_repository_runtime_hygiene",
            PilotCheckStatus.WARN,
            "Canonical repositories contain unrelated user or project-authored changes, but no known Virtuoso runtime dirtiness.",
            details,
        )
    return PilotCheck(
        "canonical_repository_runtime_hygiene",
        PilotCheckStatus.PASS,
        "Canonical repositories contain no Virtuoso-generated runtime dirtiness.",
        details,
    )


def _is_supervisor_process(pid: object) -> bool:
    if not process_is_alive(pid):
        return False
    if os.name != "posix" or not isinstance(pid, int):
        return True
    try:
        command = (Path("/proc") / str(pid) / "cmdline").read_bytes()
    except OSError:
        return False
    return b"virtuoso.supervisor" in command.replace(b"\x00", b" ")


def _matching_processes(token: bytes) -> set[int]:
    matches = set()
    if os.name != "posix" or not Path("/proc").is_dir():
        return matches
    for child in Path("/proc").iterdir():
        if not child.name.isdigit():
            continue
        try:
            command = (child / "cmdline").read_bytes().replace(b"\x00", b" ")
        except OSError:
            continue
        if token in command:
            matches.add(int(child.name))
    return matches


def _descendant_processes(root_pid: object) -> set[int]:
    if os.name != "posix" or not isinstance(root_pid, int) or root_pid <= 0:
        return set()
    parents = {}
    for child in Path("/proc").iterdir():
        if not child.name.isdigit():
            continue
        try:
            status = (child / "status").read_text(encoding="utf-8")
            parent_line = next(
                line for line in status.splitlines() if line.startswith("PPid:")
            )
            parents[int(child.name)] = int(parent_line.split()[1])
        except (OSError, StopIteration, ValueError):
            continue
    descendants = set()
    frontier = {root_pid}
    while frontier:
        children = {
            pid for pid, parent in parents.items()
            if parent in frontier and pid not in descendants
        }
        descendants.update(children)
        frontier = children
    return descendants


def verify_pilot_host(
    settings,
    *,
    current_pointer: Path,
    releases_root: Path,
    agent_runtime_root: Path,
    systemd_unit: Path,
    service_user: str = "virtuoso",
    service_group: str = "virtuoso",
    service_probe: Callable[[str], Mapping[str, object]] = _service_snapshot,
    http_probe: Callable[[str], Mapping[str, object]] = _http_probe,
    service_name: str = "virtuoso.service",
) -> HostPreflightReport:
    """Inspect deployment evidence without changing authoritative project data."""

    checks = []
    pointer_path = Path(current_pointer).absolute()
    release_root = Path(releases_root).resolve()
    pointer_ok = pointer_path.is_symlink()
    pointer_target = None
    if pointer_ok:
        try:
            pointer_target = pointer_path.resolve(strict=True)
            pointer_ok = pointer_target.parent == release_root
        except OSError:
            pointer_ok = False
    checks.append(_check(
        "current_release_pointer", pointer_ok,
        "Current release pointer is atomic and contained in the release root."
        if pointer_ok else "Current release pointer is missing, broken, or outside the release root.",
        {"pointer": str(pointer_path), "target": str(pointer_target) if pointer_target else None},
    ))

    state = PilotStateStore(settings.projects_root)
    try:
        deployment = state.deployment()
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        deployment = None
    checks.append(_check(
        "deployment_identity", deployment is not None,
        "Durable deployment identity is readable." if deployment else "Durable deployment identity is missing or invalid.",
        {"deployment_id": deployment.deployment_id if deployment else None},
    ))

    build = None
    if pointer_target is not None:
        try:
            build = DeploymentIdentity.from_dict(json.loads(
                (pointer_target / "app" / "BUILD.json").read_text(encoding="utf-8")
            ))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            build = None
    identity_ok = bool(
        deployment and build
        and deployment.deployment_id == build.deployment_id
        and deployment.architecture_version == build.architecture_version
        and build.build_revision == pointer_target.name
    )
    checks.append(_check(
        "release_identity_agreement", identity_ok,
        "Release BUILD identity agrees with durable deployment evidence."
        if identity_ok else "Release BUILD identity does not agree with durable deployment evidence.",
        {"revision": build.build_revision if build else None},
    ))

    release_store = PilotReleaseStore(settings.projects_root)
    pointer_issue = None
    try:
        durable_pointer = release_store.pointer()
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        durable_pointer = None
        pointer_issue = str(error)[:200] or error.__class__.__name__
    try:
        releases, release_issues = release_store.releases()
        release_issue_details = [item.error[:200] for item in release_issues[:20]]
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        releases, release_issues = [], [error]
        release_issue_details = [
            str(error)[:200] or error.__class__.__name__
        ]
    try:
        operations, operation_issues = release_store.operations()
        operation_issue_details = [
            item.error[:200] for item in operation_issues[:20]
        ]
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        operations, operation_issues = [], [error]
        operation_issue_details = [
            str(error)[:200] or error.__class__.__name__
        ]
    active_record = next(
        (item for item in releases if durable_pointer and item.release_id == durable_pointer.active_release_id),
        None,
    )
    release_ok = bool(
        durable_pointer and active_record and pointer_target
        and Path(durable_pointer.active_prefix).resolve() == pointer_target
        and Path(active_record.prefix).resolve() == pointer_target
        and durable_pointer.active_revision == active_record.revision
        and active_record.status.value == "active"
        and active_record.compatibility_status.value == "pass"
        and durable_pointer.previous_release_id == active_record.previous_release_id
        and pointer_issue is None and not release_issues and not operation_issues
    )
    checks.append(_check(
        "release_status", release_ok,
        "Durable release metadata agrees with the filesystem pointer."
        if release_ok else "Release metadata is missing, corrupt, or disagrees with the filesystem pointer.",
        {"active_release_id": durable_pointer.active_release_id if durable_pointer else None,
         "active_revision": durable_pointer.active_revision if durable_pointer else None,
         "active_prefix": durable_pointer.active_prefix if durable_pointer else None,
         "filesystem_prefix": str(pointer_target) if pointer_target else None,
         "active_record_found": active_record is not None,
         "active_record_revision": active_record.revision if active_record else None,
         "active_record_status": active_record.status.value if active_record else None,
         "active_record_compatibility": (
             active_record.compatibility_status.value if active_record else None
         ),
         "pointer_issue": pointer_issue,
         "release_issue_count": len(release_issues),
         "release_issues": release_issue_details,
         "operation_issue_count": len(operation_issues),
         "operation_issues": operation_issue_details},
    ))
    configured_repository = Path(
        getattr(settings, "repository_root", pointer_target or Path("."))
    ).resolve()
    release_policy_path = (
        pointer_target / "app" / "config" / "agents.pilot.example.json"
        if pointer_target is not None
        else configured_repository / "config" / "agents.pilot.example.json"
    )
    policy_compatibility, compatible_runtime_registry = (
        inspect_agent_policy_compatibility(
            settings.agent_config,
            release_policy_path=release_policy_path,
        )
    )
    agent_policy_ok = bool(
        identity_ok and release_ok and policy_compatibility.compatible
    )
    policy_details = policy_compatibility.to_dict()
    policy_details.update({
        "active_release_id": (
            durable_pointer.active_release_id if durable_pointer else None
        ),
        "active_revision": (
            durable_pointer.active_revision if durable_pointer else None
        ),
        "active_release_app": (
            str(pointer_target / "app") if pointer_target else None
        ),
        "configured_repository_root": str(configured_repository),
        "release_identity_tied": bool(identity_ok and release_ok),
    })
    checks.append(_check(
        "agent_policy_compatibility",
        agent_policy_ok,
        (
            "Actual runtime agent policy is within the active release security baseline."
            if agent_policy_ok
            else "Actual runtime agent policy is incompatible with, or cannot be tied to, the active release security baseline."
        ),
        policy_details,
    ))
    unfinished = [item.operation_id for item in operations if item.status == "started"]
    checks.append(_check(
        "unfinished_release_operations", not unfinished,
        "No unfinished release activation operation exists."
        if not unfinished else "An unfinished release activation operation requires reconciliation.",
        {"operation_ids": unfinished[:20]},
    ))

    try:
        maintenance = state.maintenance()
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        maintenance = None
    checks.append(_check(
        "maintenance_state", maintenance is not None,
        "Maintenance state is readable." if maintenance else "Maintenance state is absent or invalid.",
        {"enabled": maintenance.enabled if maintenance else None}, warning=maintenance is None,
    ))

    service = dict(service_probe(service_name))
    service_state = str(service.get("state", "unknown"))
    service_ok = service_state in {"active", "inactive"}
    checks.append(_check(
        "service_state", service_ok and service.get("result") != "failed",
        "Systemd service state is controlled." if service_ok else "Systemd service is failed or cannot be inspected.",
        service,
    ))

    config_report = validate_pilot_configuration(settings)
    checks.append(PilotCheck(
        "configuration", config_report.status,
        "Pilot configuration validation completed.",
        {"status": config_report.status.value},
    ))
    validation_path = getattr(settings, "validation_config", None)
    validation_profile = None
    try:
        if validation_path is None:
            raise ValueError("validation_configuration_path_missing")
        validation_profile = ValidationProfile.from_file(validation_path)
    except (OSError, ValueError):
        pass
    executable_checks = (
        len(validation_profile.checks) if validation_profile is not None else 0
    )
    validation_ready = bool(
        validation_profile is not None
        and (executable_checks or validation_profile.allow_no_checks)
    )
    checks.append(_check(
        "mutation_validation_evidence",
        validation_ready,
        (
            "Active validation policy has executable checks or explicitly allows none."
            if validation_ready
            else "Active validation policy has zero executable checks; mutation/test work will be not_configured."
        ),
        {
            "validation_config": str(validation_path) if validation_path else None,
            "executable_check_count": executable_checks,
            "allow_no_checks": (
                validation_profile.allow_no_checks
                if validation_profile is not None
                else False
            ),
            "configuration_mutated": False,
        },
        warning=True,
    ))

    unit_text = ""
    try:
        unit_text = Path(systemd_unit).read_text(encoding="utf-8")
    except OSError:
        pass
    expected_home = "HOME=/var/lib/virtuoso/service-home"
    expected_path = f"PATH={Path(agent_runtime_root).resolve() / 'bin'}:"
    unit_ok = expected_home in unit_text and expected_path in unit_text and "KillMode=mixed" in unit_text
    checks.append(_check(
        "service_environment", unit_ok,
        "Systemd HOME, PATH, and process ownership settings are explicit."
        if unit_ok else "Systemd HOME, PATH, or graceful process ownership settings are incomplete.",
        {"home": expected_home, "agent_path": expected_path.rstrip(":")},
    ))

    unavailable = []
    agents = []
    try:
        registry = compatible_runtime_registry
        if registry is None:
            raise ValueError("runtime_agent_policy_unreadable")
        for definition in registry.definitions(enabled_only=False):
            declared = tuple(definition.capabilities)
            if not agent_policy_ok:
                agents.append({
                    "key": definition.key,
                    "enabled": definition.enabled,
                    "version": None,
                    "available": False,
                    "capabilities": [item.value for item in declared],
                    "mutation_ready": False,
                    "runtime_count": len(definition.runtime_requirements),
                    "reason": "incompatible with active release agent policy",
                })
                continue
            if not definition.enabled:
                agents.append({
                    "key": definition.key,
                    "enabled": False,
                    "version": None,
                    "available": False,
                    "capabilities": [],
                    "mutation_ready": False,
                    "runtime_count": len(definition.runtime_requirements),
                    "reason": "disabled by agent policy",
                })
                continue
            capability, runtime = registry.inspect(definition.key)
            available = bool(capability.available and capability.supported)
            if not available:
                unavailable.append(definition.key)
            agents.append({
                "key": definition.key,
                "enabled": True,
                "version": capability.version,
                "available": available,
                "capabilities": [item.value for item in declared],
                "mutation_ready": bool(
                    available
                    and requires_workspace_mutation(declared)
                    and capability.workspace_write_supported
                ),
                "runtime_count": len(runtime),
                "reason": capability.reason,
            })
        if not agent_policy_ok:
            unavailable.append("agent_policy_incompatible")
    except (OSError, ValueError) as error:
        unavailable.append("configuration")
        agents.append({"error": str(error)[:200]})
    checks.append(_check(
        "agent_runtime", not unavailable,
        "Enabled agent executables passed safe version probes."
        if not unavailable else "One or more enabled agent runtimes are unavailable.",
        {"unavailable": unavailable, "agents": agents[:20]},
    ))
    checks.append(PilotCheck(
        "agent_authentication", PilotCheckStatus.WARN,
        "Authentication is intentionally not inferred from executable availability; operator verification is required.",
        {"network_probe_performed": False, "credential_values_read": False},
    ))

    try:
        uid = pwd.getpwnam(service_user).pw_uid
        gid = grp.getgrnam(service_group).gr_gid
        projects = Path(settings.projects_root)
        runtime_root = projects / ".virtuoso"
        permissions_ok = (
            projects.is_dir() and runtime_root.is_dir()
            and _mode_allows(projects, uid, gid, write=True, execute=True)
            and _mode_allows(runtime_root, uid, gid, write=True, execute=True)
            and not stat.S_IMODE(runtime_root.stat().st_mode) & stat.S_IWOTH
        )
    except (KeyError, OSError):
        permissions_ok = False
    checks.append(_check(
        "runtime_permissions", permissions_ok,
        "Projects and mutable .virtuoso state are service-writable without world write."
        if permissions_ok else "Projects or mutable .virtuoso state permissions violate the service-user contract.",
        {"projects_root": str(settings.projects_root), "service_user": service_user},
    ))
    checks.append(canonical_repository_runtime_hygiene(settings.projects_root))

    venv_ok = False
    if pointer_target is not None:
        try:
            venv = pointer_target / "venv"
            venv_ok = (
                _mode_allows(venv / "pyvenv.cfg", uid, gid)
                and _mode_allows(venv / "bin" / "python", uid, gid, execute=True)
            )
        except (NameError, OSError):
            venv_ok = False
    checks.append(_check(
        "venv_service_readability", venv_ok,
        "Release Python metadata and launcher are service-readable."
        if venv_ok else "Release venv is not readable/executable by the service account.",
        {"release": str(pointer_target) if pointer_target else None},
    ))

    launcher_ok = False
    if pointer_target is not None:
        try:
            launcher = pointer_target / "app" / "scripts" / "run_pilot_service.py"
            tree = ast.parse(launcher.read_text(encoding="utf-8"))
            popen_calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                           and getattr(node.func, "attr", None) == "Popen"]
            launcher_ok = bool(popen_calls) and all(
                any(item.arg == "cwd" for item in call.keywords)
                and any(item.arg == "shell" and isinstance(item.value, ast.Constant)
                        and item.value.value is False for item in call.keywords)
                for call in popen_calls
            )
        except (OSError, SyntaxError):
            launcher_ok = False
    checks.append(_check(
        "launcher_contract", launcher_ok,
        "Launcher child imports are cwd-independent and shell-free."
        if launcher_ok else "Launcher subprocess contract is invalid.",
        {"release": str(pointer_target) if pointer_target else None},
    ))

    try:
        backup = state.latest_verification()
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        backup = None
    backup_ok = bool(backup and backup.result in {"verified", "restore_verified"})
    checks.append(_check(
        "backup_verification", backup_ok,
        "A verified backup record is present." if backup_ok else "No valid verified backup record is present.",
        {"backup_id": backup.backup_id if backup else None,
         "result": backup.result if backup else None},
    ))

    remote_safe = not settings.remote_delivery_enabled and not settings.github_pr_enabled
    checks.append(_check(
        "remote_disabled_first", remote_safe,
        "Remote delivery and GitHub PR creation remain disabled."
        if remote_safe else "A remote mutation feature is enabled.",
        {"remote_delivery_enabled": settings.remote_delivery_enabled,
         "github_pr_enabled": settings.github_pr_enabled},
    ))

    http = {"skipped": service_state != "active"}
    if service_state == "active":
        http = dict(http_probe(
            f"http+unix://{settings.web_socket_path}"
            if getattr(settings, "web_bind", "tcp") == "unix"
            else f"http://{settings.web_host}:{settings.web_port}/"
        ))
    checks.append(_check(
        "http_health", service_state != "active" or bool(http.get("ok")),
        "HTTP health is responsive or not required while stopped."
        if service_state != "active" or http.get("ok") else "Running service did not answer HTTP health.",
        http,
    ))

    health = RuntimeStore(settings.projects_root).read_health()
    supervisor_pid = health.get("pid")
    supervisor_alive = _is_supervisor_process(supervisor_pid)
    supervisor_pids = _matching_processes(b"virtuoso.supervisor")
    cgroup_pids = set(service.get("pids") or [])
    stale_pids = supervisor_pids if service_state != "active" else set()
    descendants = _descendant_processes(supervisor_pid) if supervisor_alive else set()
    escaped_pids = (
        ({supervisor_pid} | descendants) - cgroup_pids
        if service_state == "active" and supervisor_alive
        else set()
    )
    stale = bool(stale_pids)
    escaped = bool(escaped_pids)
    checks.append(_check(
        "process_tree", not stale and not escaped,
        "Supervisor process ownership agrees with systemd state and cgroup."
        if not stale and not escaped else "A stale or escaped supervisor process requires operator attention.",
        {"supervisor_pid": supervisor_pid, "supervisor_alive": supervisor_alive,
         "stale": stale, "escaped": escaped,
         "stale_pids": sorted(stale_pids)[:20],
         "escaped_pids": sorted(escaped_pids)[:20],
         "tracked_descendant_count": len(descendants),
         "cgroup_pid_count": len(cgroup_pids)},
    ))

    return HostPreflightReport.create(utc_now(), "controlled-pilot-host", checks)
