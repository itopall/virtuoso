"""Read-only report of the installed release (#189).

``scripts/install_desktop_user.py`` lays a release out as
``<prefix>/releases/<commit12>/{app,venv,RELEASE.json}`` with ``current`` and
``previous`` symlinks beside ``releases``. A daemon running from such an
``app`` directory can tell which commit it was installed from and how far the
source checkout has moved on. Upgrade and rollback stay in that CLI.

The report holds commit ids, short versions and counts only: never a path, a
user name or the home directory, even though the source path is read from
``RELEASE.json`` to ask git.
"""

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

from virtuoso.git_command import GitConfigRefused, run_git_subprocess

_COMMIT = re.compile(r"[0-9a-f]{40}")
_GIT_TIMEOUT_SECONDS = 5.0
_COUNT_LIMIT = 100_000


def _record(release: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads((release / "RELEASE.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    commit = data.get("commit")
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        return None
    return data


def _git_output(source: str, *arguments: str) -> Optional[str]:
    try:
        completed = run_git_subprocess(
            ["-C", source, *arguments], check=False, timeout=_GIT_TIMEOUT_SECONDS
        )
    except (GitConfigRefused, OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()


def _short(value: Any, limit: int = 40) -> Optional[str]:
    return value[:limit] if isinstance(value, str) else None


def installed_release_report(code_root: Path) -> Dict[str, Any]:
    """Describe the release ``code_root`` (the ``app`` directory) belongs to."""
    absent: Dict[str, Any] = {
        "installed": False,
        "commit": None,
        "version": None,
        "built_at": None,
        "previous": None,
        "source_head": None,
        "behind": None,
        "commits_behind": None,
    }
    release = code_root.parent
    if code_root.name != "app" or release.parent.name != "releases":
        return absent
    recorded = _record(release)
    if recorded is None:
        return absent
    commit = recorded["commit"]

    previous = None
    link = release.parent.parent / "previous"
    if link.is_symlink():
        older = _record(link.resolve())
        if older is not None:
            previous = {"commit": older["commit"], "version": older["commit"][:12]}

    head = None
    behind = None
    commits_behind = None
    source = recorded.get("source")
    if isinstance(source, str) and source:
        output = _git_output(source, "rev-parse", "--verify", "HEAD^{commit}")
        if output and _COMMIT.fullmatch(output):
            head = output
            counted = _git_output(source, "rev-list", "--count", f"{commit}..{head}")
            if counted and counted.isdigit() and int(counted) <= _COUNT_LIMIT:
                commits_behind = int(counted)
                behind = commits_behind > 0

    return {
        "installed": True,
        "commit": commit,
        "version": commit[:12],
        "built_at": _short(recorded.get("built_at")),
        "previous": previous,
        "source_head": head,
        "behind": behind,
        "commits_behind": commits_behind,
    }
