"""Operator-verified pre-push hook directory for remote delivery (Phase 25F.3C).

Optional second layer next to virtuoso/remote/push_policy.py. A repository's own
hooks never run: Virtuoso's git keeps ``core.hooksPath=/dev/null`` for every
command. Only when the operator turns this layer on does the remote delivery
push (and nothing else) run with ``core.hooksPath`` set to a directory the
operator installed outside every repository, holding exactly the shared
pre-push dispatcher and its guard copy, pinned by SHA-256 in Virtuoso's own
environment (not in the directory):

  VIRTUOSO_PREPUSH_HOOKS=required
  VIRTUOSO_PREPUSH_HOOKS_DIR=/absolute/dir
  VIRTUOSO_PREPUSH_HOOKS_SHA256=pre-push=<hex>,git-guard/pre_push_guard.py=<hex>

With ``required`` set, a missing setting, a missing or extra file, a symlink, a
writable-by-others path, a foreign owner or a SHA-256 mismatch refuses the push
(fail closed). The directory is verified on every push. Default ``off``: the
in-process policy alone decides.
"""

import hashlib
import os
import stat
from dataclasses import dataclass
from typing import Dict, Mapping, Optional

MODE_ENV = "VIRTUOSO_PREPUSH_HOOKS"
DIR_ENV = "VIRTUOSO_PREPUSH_HOOKS_DIR"
PINS_ENV = "VIRTUOSO_PREPUSH_HOOKS_SHA256"
FILES = ("pre-push", "git-guard/pre_push_guard.py")
ENTRIES = frozenset({"pre-push", "git-guard", "git-guard/pre_push_guard.py"})
MAX_HOOK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class HookSetup:
    mode: str
    path: Optional[str] = None
    reason: Optional[str] = None


def parse_pins(raw: str) -> Optional[Dict[str, str]]:
    pins = {}
    for item in (raw or "").split(","):
        name, sep, digest = item.strip().partition("=")
        digest = digest.strip().lower()
        if not sep or name in pins or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            return None
        pins[name.strip()] = digest
    return pins if set(pins) == set(FILES) else None


def _owner_ok(info) -> bool:
    return info.st_uid in (0, os.getuid()) and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def _sha256(path: str) -> Optional[str]:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        data = handle.read(MAX_HOOK_BYTES + 1)
    if len(data) > MAX_HOOK_BYTES:
        return None
    digest.update(data)
    return digest.hexdigest()


def verify(directory: str, pins: Optional[Mapping[str, str]]) -> Optional[str]:
    """None when ``directory`` holds exactly the pinned hook files, else a reason."""
    if pins is None:
        return "prepush_hooks_pins_invalid"
    if not directory or not os.path.isabs(directory) or os.path.normpath(directory) != directory:
        return "prepush_hooks_dir_invalid"
    try:
        if os.path.realpath(directory) != directory:
            return "prepush_hooks_dir_symlink"
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or not _owner_ok(info):
            return "prepush_hooks_dir_unsafe"
        found = set()
        for current, dirs, files in os.walk(directory, followlinks=False):
            for name in dirs + files:
                full = os.path.join(current, name)
                relative = os.path.relpath(full, directory)
                found.add(relative)
                entry = os.lstat(full)
                if stat.S_ISLNK(entry.st_mode):
                    return "prepush_hooks_symlink"
                if not _owner_ok(entry):
                    return "prepush_hooks_dir_unsafe"
        if found - ENTRIES:
            return "prepush_hooks_unexpected_entry"
        for relative in FILES:
            full = os.path.join(directory, relative)
            if relative not in found or not stat.S_ISREG(os.lstat(full).st_mode):
                return "prepush_hook_missing"
            if _sha256(full) != pins[relative]:
                return "prepush_hook_sha_mismatch"
        if not os.access(os.path.join(directory, "pre-push"), os.X_OK):
            return "prepush_hook_not_executable"
    except OSError:
        return "prepush_hooks_unreadable"
    return None


def resolve(environ: Optional[Mapping[str, str]] = None) -> HookSetup:
    environ = os.environ if environ is None else environ
    mode = environ.get(MODE_ENV, "off").strip().lower()
    if mode in ("", "off"):
        return HookSetup("off")
    if mode != "required":
        return HookSetup(mode, None, "prepush_hooks_mode_invalid")
    directory = environ.get(DIR_ENV, "").strip()
    reason = verify(directory, parse_pins(environ.get(PINS_ENV, "")))
    return HookSetup("required", None if reason else directory, reason)


__all__ = ["DIR_ENV", "FILES", "HookSetup", "MODE_ENV", "PINS_ENV", "parse_pins", "resolve", "verify"]
