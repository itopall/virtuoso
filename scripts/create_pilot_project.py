#!/usr/bin/env python3
"""Create an isolated Git-backed pilot project; policy activation remains separate."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.configuration import Settings
from virtuoso.git_command import run_git_subprocess
from virtuoso.storage.project_store import ProjectStore


def run(arguments):
    run_git_subprocess(arguments)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("--git-name", required=True)
    parser.add_argument("--git-email", required=True)
    args = parser.parse_args(argv)
    settings = Settings.from_environment()
    target = settings.projects_root / args.name
    if target.exists() and any(target.iterdir()):
        print("Pilot project target must be empty", file=sys.stderr)
        return 2
    try:
        project = ProjectStore.from_name(settings.projects_root, args.name)
        run(["init", "-b", "main", str(project.project_path)])
        run(["-C", str(project.project_path), "config", "user.name", args.git_name])
        run(["-C", str(project.project_path), "config", "user.email", args.git_email])
        (project.project_path / "README.md").write_text(f"# {project.project_name}\n", encoding="utf-8")
        project.context_path.write_text(project.default_context(), encoding="utf-8")
        project.conventions_path.write_text(project.default_conventions(), encoding="utf-8")
        run([
            "-C", str(project.project_path), "add",
            "README.md", ".ai/CONTEXT.md", ".ai/conventions.md",
        ])
        run(["-C", str(project.project_path), "commit", "-m", "chore: initialize controlled pilot project"])
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Pilot project creation failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps({
        "project": project.project_name,
        "path": str(project.project_path),
        "remote_enabled": False,
        "policy": "legacy-safe until an operator explicitly drafts and activates a profile",
        "recommended_profile": "standard",
    }, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
