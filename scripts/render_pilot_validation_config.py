#!/usr/bin/env python3
"""Render and schema-check the operator-controlled pilot validation profile."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.core.validation import ValidationProfile
from virtuoso.pilot_installation import render_pilot_validation_configuration


def main(argv=None) -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--template",
        type=Path,
        default=root / "config" / "validation.pilot.example.json",
    )
    parser.add_argument(
        "--current-pointer", type=Path, default=Path("/opt/virtuoso-current")
    )
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    output = args.output.absolute()
    if output.exists() or output.is_symlink():
        print("Validation output must be a new regular path", file=sys.stderr)
        return 2
    created = False
    try:
        rendered = render_pilot_validation_configuration(
            args.template.read_text(encoding="utf-8"),
            service_python=args.current_pointer.absolute() / "venv" / "bin" / "python",
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as handle:
            handle.write(rendered)
        created = True
        profile = ValidationProfile.from_file(output)
    except (OSError, ValueError) as error:
        if created:
            output.unlink(missing_ok=True)
        print(f"Pilot validation rendering failed: {error}", file=sys.stderr)
        return 2
    print(
        f"Rendered {len(profile.checks)} validation check(s) to {output}; "
        "configuration was not activated."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
