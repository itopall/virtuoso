#!/usr/bin/env python3
"""Operate the skill bundle (ADR 0030) without touching the running service.

    skill_bundle_admin.py status   --config FILE --store DIR
    skill_bundle_admin.py activate --config FILE --store DIR --bundle ID [--label WORD]
    skill_bundle_admin.py rollback --config FILE --store DIR [--label WORD]
    skill_bundle_admin.py journal  --store DIR

activate/rollback verify the bundle, rewrite the configuration atomically
(0600) and append to <store>/activations.jsonl. The service reads the
configuration at start, so a change takes effect on its next restart, which
stays the operator's step. Output is JSON without host paths.
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.agents.capabilities import AgentTaskCapability  # noqa: E402
from virtuoso.skill_bundle import (  # noqa: E402
    SKILL_BUNDLE_REQUIRED,
    SkillBundleError,
    activate_bundle,
    preflight,
    read_journal,
    rollback_bundle,
)

CAPABILITIES = tuple(item.value for item in AgentTaskCapability)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("status", "activate", "rollback"):
        command = commands.add_parser(name)
        command.add_argument("--config", required=True, type=Path)
        command.add_argument("--store", required=True, type=Path)
        if name == "activate":
            command.add_argument("--bundle", required=True)
        if name != "status":
            command.add_argument("--label", default=name if name == "rollback" else "operator")
    journal = commands.add_parser("journal")
    journal.add_argument("--store", required=True, type=Path)
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "status":
            output = preflight(SKILL_BUNDLE_REQUIRED, box_required=True, config_path=arguments.config,
                               store=arguments.store, capabilities=CAPABILITIES)
        elif arguments.command == "activate":
            output = activate_bundle(arguments.config, arguments.store, arguments.bundle,
                                     capabilities=CAPABILITIES, label=arguments.label)
        elif arguments.command == "rollback":
            output = rollback_bundle(arguments.config, arguments.store, capabilities=CAPABILITIES,
                                     label=arguments.label)
        else:
            output = read_journal(arguments.store)
    except SkillBundleError as error:
        print(json.dumps({"refused": error.code}), file=sys.stderr)
        return 2
    print(json.dumps(output, indent=2, sort_keys=True))
    if arguments.command == "status" and not output["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
