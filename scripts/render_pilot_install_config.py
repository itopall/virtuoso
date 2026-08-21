#!/usr/bin/env python3
"""Render pilot templates for an explicit installation layout."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.core.validation import ValidationProfile
from virtuoso.pilot_installation import PilotInstallLayout


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--config-dir", required=True, type=Path)
    parser.add_argument("--projects-root", required=True, type=Path)
    parser.add_argument("--agent-runtime-root", required=True, type=Path)
    parser.add_argument("--current-pointer", type=Path)
    parser.add_argument("--env-template", required=True, type=Path)
    parser.add_argument("--agent-template", required=True, type=Path)
    parser.add_argument("--validation-template", required=True, type=Path)
    parser.add_argument("--env-output", required=True, type=Path)
    parser.add_argument("--agent-output", required=True, type=Path)
    parser.add_argument("--validation-output", required=True, type=Path)
    args = parser.parse_args(argv)
    layout = PilotInstallLayout(
        args.prefix, args.config_dir, args.projects_root, args.agent_runtime_root,
        args.current_pointer,
    )
    args.env_output.write_text(
        layout.render_environment(args.env_template.read_text(encoding="utf-8")),
        encoding="utf-8",
    )
    args.agent_output.write_text(
        layout.render_agent_configuration(
            args.agent_template.read_text(encoding="utf-8")
        ),
        encoding="utf-8",
    )
    args.validation_output.write_text(
        layout.render_validation_configuration(
            args.validation_template.read_text(encoding="utf-8")
        ),
        encoding="utf-8",
    )
    ValidationProfile.from_file(args.validation_output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
