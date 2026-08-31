#!/usr/bin/env python3
"""Single-command controlled-pilot operator workflows."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.configuration import Settings
from virtuoso.core.authorization import AuthorizationService
from virtuoso.core.redaction import ConservativeContextRedactor
from virtuoso.pilot_deployment import (
    AgentConfigMigrator,
    DeploymentMaintenanceController,
    PilotDeploymentError,
    PilotDeploymentOrchestrator,
    SystemdServiceController,
)
from virtuoso.pilot_host_verification import verify_pilot_host
from virtuoso.pilot_operations import parse_env_file
from virtuoso.release_operations import PilotReleaseError, PilotReleaseManager
from virtuoso.storage.authorization_policy import load_authorization_policy
from virtuoso.storage.pilot_deployment_store import PilotDeploymentStore


def _orchestrator(args):
    values = dict(os.environ)
    values.update(parse_env_file(args.env_file))
    source = args.source or Path(
        values.get("VIRTUOSO_RELEASE_SOURCE", str(Path.cwd()))
    ).resolve()
    if not (source / ".git").is_dir():
        raise PilotDeploymentError(
            "pilot_deployment_source_must_be_git_checkout; set "
            "VIRTUOSO_RELEASE_SOURCE or run from the verified source checkout"
        )
    values["VIRTUOSO_REPOSITORY_ROOT"] = str(args.current_pointer / "app")
    values["VIRTUOSO_PROJECTS_ROOT"] = str(args.projects_root)
    raw_agent_config = Path(values.get(
        "VIRTUOSO_AGENT_CONFIG", str(args.config_dir / "agents.json")
    )).absolute()
    settings = Settings.from_environment(values)
    authorization = AuthorizationService(
        load_authorization_policy(settings.authorization_config)
    )
    principal = authorization.resolve_principal(
        args.principal or settings.web_principal
    )
    service = SystemdServiceController()
    manager = PilotReleaseManager(
        projects_root=args.projects_root,
        config_dir=args.config_dir,
        releases_root=args.releases_root,
        current_pointer=args.current_pointer,
        source_root=source,
        agent_runtime_root=args.agent_runtime_root,
        service_user=args.service_user,
        service_group=args.service_group,
        authorization=authorization,
        service_state_probe=service.state,
    )

    def host_verifier():
        active_values = dict(values)
        active_values["VIRTUOSO_REPOSITORY_ROOT"] = str(
            args.current_pointer / "app"
        )
        active_settings = Settings.from_environment(active_values)
        return verify_pilot_host(
            active_settings,
            current_pointer=args.current_pointer,
            releases_root=args.releases_root,
            agent_runtime_root=args.agent_runtime_root,
            systemd_unit=args.systemd_unit,
            service_user=args.service_user,
            service_group=args.service_group,
        )

    return PilotDeploymentOrchestrator(
        manager=manager,
        principal=principal,
        runtime_agent_config=raw_agent_config,
        service=service,
        maintenance=DeploymentMaintenanceController(
            projects_root=args.projects_root,
            authorization=authorization,
            reader_group=args.service_group,
        ),
        deployment_store=PilotDeploymentStore(
            args.projects_root,
            lock_root=args.releases_root,
            reader_group=args.service_group,
        ),
        host_verifier=host_verifier,
        config_migrator=AgentConfigMigrator(raw_agent_config),
    )


def _print_human(result: dict) -> None:
    status = str(result.get("status", "unknown")).upper()
    print(f"Pilot deployment: {status}")
    print(f"Revision: {result.get('revision')}")
    print(f"Stage: {result.get('stage')}")
    if result.get("config_migration_required"):
        migration = result.get("config_migration", {})
        if migration.get("auto_proposable"):
            print("Runtime agent policy requires an explicitly authorized safe narrowing.")
            for change in migration.get("changes", []):
                print(
                    f"  {change['agent']}.{change['field']}: "
                    f"{json.dumps(change['before'])} -> {json.dumps(change['after'])}"
                )
            if result.get("status") == "blocked":
                print("Re-run with --approve-config-migration after reviewing this plan.")
        else:
            print(
                "Runtime agent policy requires manual reconciliation; "
                "no automatic safe narrowing was proposed."
            )
            for blocker in migration.get("blockers", []):
                print(f"  Migration blocker: {blocker}")
    for blocker in result.get("blockers", []):
        print(f"Blocked: {blocker}")
    if result.get("error"):
        print(f"Error: {result['error']}")
    if result.get("recovery_status"):
        print(f"Recovery: {result['recovery_status']}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path("/etc/virtuoso/virtuoso.env"))
    parser.add_argument("--config-dir", type=Path, default=Path("/etc/virtuoso"))
    parser.add_argument("--projects-root", type=Path, default=Path("/var/lib/virtuoso/projects"))
    parser.add_argument("--releases-root", type=Path, default=Path("/opt/virtuoso-releases"))
    parser.add_argument("--current-pointer", type=Path, default=Path("/opt/virtuoso-current"))
    parser.add_argument("--agent-runtime-root", type=Path, default=Path("/opt/virtuoso-agent-runtime"))
    parser.add_argument("--systemd-unit", type=Path, default=Path("/etc/systemd/system/virtuoso.service"))
    parser.add_argument("--source", type=Path)
    parser.add_argument("--service-user", default="virtuoso")
    parser.add_argument("--service-group", default="virtuoso")
    parser.add_argument("--principal")
    parser.add_argument("--json", action="store_true")
    subparsers = parser.add_subparsers(dest="command", required=True)
    deploy = subparsers.add_parser("deploy")
    deploy.add_argument("revision")
    deploy.add_argument("--plan", action="store_true")
    deploy.add_argument("--approve-config-migration", action="store_true")
    args = parser.parse_args(argv)
    try:
        orchestrator = _orchestrator(args)
        result = (
            orchestrator.plan(args.revision)
            if args.plan
            else orchestrator.deploy(
                args.revision,
                approve_config_migration=args.approve_config_migration,
            )
        )
    except (OSError, ValueError, PermissionError, PilotReleaseError, PilotDeploymentError) as error:
        result = {
            "schema_version": 1,
            "status": "failed",
            "stage": "preflight",
            "error": ConservativeContextRedactor().redact_text(
                str(error) or error.__class__.__name__, max_chars=500
            ),
        }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        _print_human(result)
    if result.get("status") in {"success", "ready"}:
        return 0
    if result.get("status") == "failed_recovered":
        return 3
    if result.get("status") == "failed_maintenance_required":
        return 4
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
