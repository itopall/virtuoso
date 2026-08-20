#!/usr/bin/env python3
"""Prepare, validate, and atomically activate controlled pilot releases."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.configuration import Settings
from virtuoso.core.authorization import AuthorizationService
from virtuoso.pilot_operations import parse_env_file
from virtuoso.release_operations import PilotReleaseError, PilotReleaseManager
from virtuoso.storage.authorization_policy import load_authorization_policy


def _manager(args):
    values = dict(os.environ)
    if args.env_file.is_file():
        values.update(parse_env_file(args.env_file))
    values["VIRTUOSO_REPOSITORY_ROOT"] = str(args.source.resolve())
    values["VIRTUOSO_PROJECTS_ROOT"] = str(args.projects_root.resolve())
    settings = Settings.from_environment(values)
    authorization = AuthorizationService(
        load_authorization_policy(settings.authorization_config)
    )
    principal = authorization.resolve_principal(args.principal or settings.web_principal)
    manager = PilotReleaseManager(
        projects_root=args.projects_root,
        config_dir=args.config_dir,
        releases_root=args.releases_root,
        current_pointer=args.current_pointer,
        source_root=args.source,
        agent_runtime_root=args.agent_runtime_root,
        service_user=args.service_user,
        service_group=args.service_group,
        authorization=authorization,
    )
    return manager, principal


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path("/etc/virtuoso/virtuoso.env"))
    parser.add_argument("--config-dir", type=Path, default=Path("/etc/virtuoso"))
    parser.add_argument("--projects-root", type=Path, default=Path("/var/lib/virtuoso/projects"))
    parser.add_argument("--releases-root", type=Path, default=Path("/opt/virtuoso-releases"))
    parser.add_argument("--current-pointer", type=Path, default=Path("/opt/virtuoso-current"))
    parser.add_argument("--agent-runtime-root", type=Path, default=Path("/opt/virtuoso-agent-runtime"))
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--service-user", default="virtuoso")
    parser.add_argument("--service-group", default="virtuoso")
    parser.add_argument("--principal")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("status")
    prepare = subparsers.add_parser("prepare")
    prepare.add_argument("--revision", required=True)
    validate = subparsers.add_parser("validate")
    validate.add_argument("--release-id", required=True)
    validate.add_argument("--revision", required=True)
    activate = subparsers.add_parser("activate")
    activate.add_argument("--release-id", required=True)
    activate.add_argument("--revision", required=True)
    activate.add_argument("--rollback", action="store_true")
    reconcile = subparsers.add_parser("reconcile")
    reconcile.add_argument("--operation-id", required=True)
    adopt = subparsers.add_parser("adopt-current")
    adopt.add_argument("--legacy-prefix", type=Path, default=Path("/opt/virtuoso"))
    rollback = subparsers.add_parser("rollback-plan")
    rollback.add_argument("--release-id", required=True)
    rollback.add_argument("--revision", required=True)
    args = parser.parse_args(argv)
    try:
        manager, principal = _manager(args)
        if args.command == "status":
            result = manager.status(principal=principal)
        elif args.command == "prepare":
            result = manager.prepare(args.revision, principal=principal).to_dict()
        elif args.command == "validate":
            result = manager.validate(args.release_id, args.revision, principal=principal)
            if hasattr(result, "to_dict"):
                result = result.to_dict()
        elif args.command == "activate":
            result = manager.activate(
                args.release_id, args.revision, principal=principal,
                rollback=args.rollback,
            ).to_dict()
        elif args.command == "reconcile":
            result = manager.reconcile(args.operation_id, principal=principal).to_dict()
        elif args.command == "adopt-current":
            result = manager.adopt_current(args.legacy_prefix, principal=principal).to_dict()
        else:
            result = manager.rollback_plan(
                args.release_id, args.revision, principal=principal
            )
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    except (OSError, ValueError, PilotReleaseError) as error:
        print(f"Pilot release operation refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
