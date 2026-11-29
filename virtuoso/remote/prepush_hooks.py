"""Operator-verified pre-push hook directory for remote delivery (ADR 0031).

Optional second layer next to virtuoso/remote/push_policy.py. A repository's own
hooks never run: Virtuoso's git keeps ``core.hooksPath=/dev/null`` for every
command. Only when the operator turns this layer on does the remote delivery
push (and nothing else) run a pre-push hook, and then never from the operator's
directory itself but from a private copy made for that one push:

  VIRTUOSO_PREPUSH_HOOKS=required
  VIRTUOSO_PREPUSH_HOOKS_DIR=/absolute/dir
  VIRTUOSO_PREPUSH_HOOKS_SHA256=pre-push=<hex>,git-guard/pre_push_guard.py=<hex>

Verification (``verify``), fail closed: the directory holds exactly the pinned
files; no symlink, no hard link, no foreign owner, nothing writable by group or
others; every directory above it is owned by root or the service user and cannot
let another user replace what lies below (group-writable only for the user's own
private group, other-writable only with the sticky bit over an entry owned by
root or the service user). Pins live in Virtuoso's environment, not the directory.

Staging (``staged``): the pinned files are read through descriptors opened without
following links, checked again (regular file, one link, owner, mode, SHA-256 of the
bytes read), written with exactly those bytes into a new private directory
(``mkdtemp``, 0700, files created exclusively), hashed again from the copy, made
read-only and handed to git. The copy is removed when the push returns, fails,
raises or times out. A change to the operator's directory after staging does not
reach the running push.

Limit (stated, not hidden): code running as the same user as Virtuoso can change
the private copy, the operator's directory or Virtuoso itself. This layer guards
against other local users, accidental edits and swaps between verification and
use. It is not isolation from the service user's own processes. Keep the hook
directory outside the agent box and outside every repository.
"""

import contextlib
import grp
import hashlib
import os
import pwd
import shutil
import stat
import tempfile
from dataclasses import dataclass
from typing import Dict, Generator, Mapping, Optional

MODE_ENV = "VIRTUOSO_PREPUSH_HOOKS"
DIR_ENV = "VIRTUOSO_PREPUSH_HOOKS_DIR"
PINS_ENV = "VIRTUOSO_PREPUSH_HOOKS_SHA256"
STAGE_ROOT_ENV = "VIRTUOSO_PREPUSH_STAGE_ROOT"
FILES = ("pre-push", "git-guard/pre_push_guard.py")
ENTRIES = frozenset({"pre-push", "git-guard", "git-guard/pre_push_guard.py"})
MAX_HOOK_BYTES = 1024 * 1024
STAGE_PREFIX = "virtuoso-prepush-"
_lstat = os.lstat  # ancestors_problem reads through this (tests substitute synthetic owners/modes)


@dataclass(frozen=True)
class HookSetup:
    mode: str
    path: Optional[str] = None
    reason: Optional[str] = None
    pins: Optional[Mapping[str, str]] = None


class HookStageError(Exception):
    """Staging refused; ``reason`` is the delivery failure reason."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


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


def _private_group(gid: int) -> bool:
    """True when ``gid`` is the service user's own private group: its primary group,
    with no other member and no other user having it as primary group."""
    try:
        me = pwd.getpwuid(os.getuid())
        group = grp.getgrgid(gid)
    except KeyError:
        return False
    if gid != me.pw_gid or any(member != me.pw_name for member in group.gr_mem):
        return False
    return all(entry.pw_uid == me.pw_uid for entry in pwd.getpwall() if entry.pw_gid == gid)


def ancestors_problem(directory: str) -> Optional[str]:
    """None when no directory above ``directory`` lets another user rename, replace or
    remove what lies below it; else ``prepush_hooks_parent_unsafe``."""
    below, path = directory, os.path.dirname(directory)
    while True:
        info = _lstat(path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid()):
            return "prepush_hooks_parent_unsafe"
        others_write = bool(info.st_mode & stat.S_IWOTH) or (
            bool(info.st_mode & stat.S_IWGRP) and not _private_group(info.st_gid))
        if others_write:
            # only the sticky bit keeps other writers from renaming an entry they do not own
            if not info.st_mode & stat.S_ISVTX or _lstat(below).st_uid not in (0, os.getuid()):
                return "prepush_hooks_parent_unsafe"
        if path == os.path.dirname(path):
            return None
        below, path = path, os.path.dirname(path)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256(path: str) -> Optional[str]:
    with open(path, "rb") as handle:
        data = handle.read(MAX_HOOK_BYTES + 1)
    return None if len(data) > MAX_HOOK_BYTES else _sha256_bytes(data)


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
        problem = ancestors_problem(directory)
        if problem:
            return problem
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
                if stat.S_ISREG(entry.st_mode) and entry.st_nlink != 1:
                    return "prepush_hook_hardlinked"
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
    pins = parse_pins(environ.get(PINS_ENV, ""))
    reason = verify(directory, pins)
    return HookSetup("required", None if reason else directory, reason, None if reason else pins)


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _read_pinned(directory: str, pins: Mapping[str, str]) -> Dict[str, bytes]:
    """The pinned files' bytes, read through descriptors that never follow a link."""
    blobs: Dict[str, bytes] = {}
    try:
        top = os.open(directory, _DIR_FLAGS)
    except OSError:
        raise HookStageError("prepush_hooks_unreadable")
    try:
        if not _owner_ok(os.fstat(top)):
            raise HookStageError("prepush_hooks_dir_unsafe")
        for relative in FILES:
            parent_fd, name, sub = top, relative, None
            if "/" in relative:
                head, name = relative.split("/", 1)
                sub = os.open(head, _DIR_FLAGS, dir_fd=top)
                parent_fd = sub
            try:
                if sub is not None and not _owner_ok(os.fstat(sub)):
                    raise HookStageError("prepush_hooks_dir_unsafe")
                fd = os.open(name, _FILE_FLAGS, dir_fd=parent_fd)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode):
                        raise HookStageError("prepush_hook_missing")
                    if info.st_nlink != 1:
                        raise HookStageError("prepush_hook_hardlinked")
                    if not _owner_ok(info):
                        raise HookStageError("prepush_hooks_dir_unsafe")
                    if relative == "pre-push" and not info.st_mode & stat.S_IXUSR:
                        raise HookStageError("prepush_hook_not_executable")
                    chunks, size = [], 0
                    while size <= MAX_HOOK_BYTES:
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        size += len(chunk)
                    data = b"".join(chunks)
                finally:
                    os.close(fd)
            finally:
                if sub is not None:
                    os.close(sub)
            if len(data) > MAX_HOOK_BYTES or _sha256_bytes(data) != pins[relative]:
                raise HookStageError("prepush_hook_sha_mismatch")
            blobs[relative] = data
    except OSError:
        raise HookStageError("prepush_hooks_unreadable")
    finally:
        os.close(top)
    return blobs


def _write_new(path: str, data: bytes, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)


def _remove(stage: str) -> None:
    for current, dirs, _files in os.walk(stage):
        for name in dirs:
            os.chmod(os.path.join(current, name), 0o700)
    os.chmod(stage, 0o700)
    shutil.rmtree(stage)


@contextlib.contextmanager
def staged(directory: str, pins: Mapping[str, str], stage_root: Optional[str] = None) -> Generator[str, None, None]:
    """Verify ``directory`` and yield a private, read-only copy of its pinned files
    for one push; the copy is removed on every exit. Raises HookStageError."""
    reason = verify(directory, pins)
    if reason:
        raise HookStageError(reason)
    blobs = _read_pinned(directory, pins)
    root = stage_root or os.environ.get(STAGE_ROOT_ENV) or tempfile.gettempdir()
    stage = None
    try:
        try:
            stage = tempfile.mkdtemp(prefix=STAGE_PREFIX, dir=root)
            if ancestors_problem(stage) or not _owner_ok(os.lstat(stage)):
                raise HookStageError("prepush_stage_unsafe")
            os.mkdir(os.path.join(stage, "git-guard"), 0o700)
            for relative, data in blobs.items():
                _write_new(os.path.join(stage, relative), data, 0o700 if relative == "pre-push" else 0o600)
            for relative in FILES:
                if _sha256(os.path.join(stage, relative)) != pins[relative]:
                    raise HookStageError("prepush_stage_mismatch")
            os.chmod(os.path.join(stage, "git-guard"), 0o500)
            os.chmod(stage, 0o500)
        except OSError:
            raise HookStageError("prepush_stage_failed")
        yield stage
    finally:
        if stage is not None:
            with contextlib.suppress(OSError):
                _remove(stage)


@contextlib.contextmanager
def hooks_path_for(setup: HookSetup) -> Generator[str, None, None]:
    """``os.devnull`` when the layer is off; otherwise a staged private copy."""
    if setup.path is None:
        yield os.devnull
        return
    if setup.pins is None:
        raise HookStageError("prepush_hooks_pins_invalid")
    with staged(setup.path, setup.pins) as stage:
        yield stage


__all__ = [
    "DIR_ENV", "FILES", "HookSetup", "HookStageError", "MODE_ENV", "PINS_ENV", "STAGE_ROOT_ENV",
    "ancestors_problem", "hooks_path_for", "parse_pins", "resolve", "staged", "verify",
]
