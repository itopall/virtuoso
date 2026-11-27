#!/usr/bin/env python3
"""Build a sealed, content-addressed skill bundle (ADR 0030) and print its id.

    build_skill_bundle.py --store DIR --skill NAME=DIR [--skill ...]
                          [--source NAME=KEY:VALUE ...]

Only builds into ``--store``; activating a bundle is a separate operator step
(``active_bundle`` in the skill configuration). Nothing is executed from the
skill directories.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.skill_bundle import SkillBundleError, build_bundle  # noqa: E402


def _pairs(values, separator="="):
    result = {}
    for value in values or ():
        name, sep, rest = value.partition(separator)
        if not sep or not name or not rest:
            raise SystemExit(f"expected NAME{separator}VALUE, got {value!r}")
        result.setdefault(name, []).append(rest)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--skill", action="append", required=True, help="NAME=DIRECTORY")
    parser.add_argument("--source", action="append", help="NAME=KEY:VALUE provenance, e.g. NAME=commit:abc")
    arguments = parser.parse_args(argv)
    skills = {}
    for name, paths in _pairs(arguments.skill).items():
        if len(paths) != 1:
            raise SystemExit(f"skill {name} given twice")
        skills[name] = Path(paths[0])
    provenance = {}
    for name, items in _pairs(arguments.source).items():
        provenance[name] = dict(item.split(":", 1) for item in items if ":" in item)
    try:
        print(build_bundle(arguments.store, skills, provenance))
    except SkillBundleError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
