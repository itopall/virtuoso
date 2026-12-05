"""One fresh home per agent run; only the login carries over.

An agent CLI (claude, codex, agy) reads its home as configuration: hooks,
MCP servers, notify commands, global instructions, skills, plugins,
memories, session history. Whatever one run writes there would be read by
the next run of any task in any project. So each run gets its own home under
``<runs root>/<cli>-<id>/`` (0700):

* the CLI's credential file is copied in from the persistent home (the
  agent environment's HOME, ``CODEX_HOME`` for codex, or ``AGY_HOME`` for
  agy when the operator configured it), read without following a symlink
  below that home and bounded;
* the CLI's configuration files are written from a template (claude's
  onboarding/account keys are kept, nothing else);
* nothing else: no hook, MCP server, skill or history reaches the run.

When the run ends, a credential the CLI changed (an OAuth refresh) is written
back to the persistent home, atomically (temporary file + rename) and under
the CLI's lock, only when it changed and is JSON, and only over a regular
file or nothing (a symlink or directory there is left alone). Then the run
home is removed. A run whose process died (SIGKILL) leaves its home and an
unlocked lock file; the next start of that CLI writes its login back and
removes it the same way.

The persistent home is never pruned or otherwise changed: it may be the
operator's own home. Everything in the run homes is handled through
directory descriptors without following a symlink.

Source: the agent-box branch's ``agent_home.py`` (8a: run homes), adapted
so that the persistent home is read-only apart from the login write-back.
"""

import fcntl
import hashlib
import json
import os
import shutil
import stat
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Mapping, Optional, Tuple

MAX_CREDENTIAL_BYTES = 1024 * 1024
MAX_TEMPLATE_SOURCE_BYTES = 1024 * 1024
MAX_KEPT_TREE_BYTES = 512 * 1024 * 1024
RUNS = "runs"

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class AgentHomeError(OSError):
    """A run home cannot be prepared safely; the agent must not start."""


# ExecutionResult.error_type of a run refused for a missing login.
AGENT_CREDENTIALS_MISSING = "agent_credentials_missing"


class AgentCredentialsMissing(AgentHomeError):
    """The CLI has no login a run home can carry: no credential file at the
    persistent home and no login variable in the agent environment. A login
    kept in a keyring (Secret Service) never reaches a run home or the box."""


# Agent environment variables that are a login by themselves (a base URL or
# CODEX_HOME only says where to go or look).
LOGIN_VARIABLES = (
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
)


Render = Callable[[Optional[bytes], Optional[Path]], bytes]


@dataclass(frozen=True)
class HomeProfile:
    name: str
    # The login, relative to the persistent home; copied in, written back.
    credentials: Tuple[str, ...]
    # Written at every start: path -> render(persistent bytes or None, workspace).
    templates: Mapping[str, Render] = field(default_factory=dict)
    # Directories copied from the persistent home as they are (no links).
    kept_trees: Tuple[str, ...] = ()
    # (variable, prefix): when the agent environment has ``variable``, paths
    # under ``prefix`` live in that directory instead of the persistent home,
    # and the run gets ``variable`` pointing at its own ``prefix``.
    redirect: Optional[Tuple[str, str]] = None
    # When the agent environment has this variable, it names the whole
    # persistent home of this CLI in place of HOME (a separate login home: agy
    # keeps the host login in the keyring, which no box reaches). The run gets
    # the variable pointing at its own home, so the host path never reaches
    # the agent. The CLI itself does not read it.
    home_variable: Optional[str] = None
    # The CLI cannot run without a login: a run home is refused before the
    # agent starts when neither a credential file nor a login variable exists.
    login_required: bool = False


def _json(value) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


# The keys of ~/.claude.json a logged-in, onboarded claude needs; the rest
# (mcpServers, other projects' settings and allowed tools) is dropped.
CLAUDE_STATE_KEYS = (
    "oauthAccount", "userID", "hasCompletedOnboarding", "lastOnboardingVersion",
    "firstStartTime", "installMethod",
)


def _claude_state(existing: Optional[bytes], workspace: Optional[Path]) -> bytes:
    kept = {}
    try:
        previous = json.loads(existing.decode("utf-8")) if existing else {}
    except (UnicodeDecodeError, ValueError):
        previous = {}
    if isinstance(previous, dict):
        kept = {key: previous[key] for key in CLAUDE_STATE_KEYS if key in previous}
    kept["projects"] = (
        {str(workspace): {"hasTrustDialogAccepted": True}} if workspace else {}
    )
    return _json(kept)


def _codex_config(existing: Optional[bytes], workspace: Optional[Path]) -> bytes:
    if workspace is None:
        return b""
    # A JSON string is a valid TOML basic string.
    return f'[projects.{json.dumps(str(workspace))}]\ntrust_level = "trusted"\n'.encode("utf-8")


def agy_settings(
    existing: Optional[bytes], workspace: Optional[Path],
    permissions: Optional[Mapping[str, List[str]]] = None,
) -> bytes:
    """agy's run-home settings.json: the trusted workspace and, when given,
    the ADR 0035 ``permissions`` block. Never built from ``existing``."""
    del existing
    settings: Dict[str, object] = {"trustedWorkspaces": [str(workspace)] if workspace else []}
    if permissions:
        settings["permissions"] = {key: list(value) for key, value in permissions.items()}
    return _json(settings)


def _agy_settings(existing: Optional[bytes], workspace: Optional[Path]) -> bytes:
    return agy_settings(existing, workspace)


PROFILES: Dict[str, HomeProfile] = {
    "claude": HomeProfile(
        "claude",
        credentials=(".claude/.credentials.json",),
        login_required=True,
        templates={
            ".claude/settings.json": lambda existing, workspace: _json({}),
            ".claude.json": _claude_state,
        },
    ),
    "codex": HomeProfile(
        "codex",
        credentials=(".codex/auth.json",),
        templates={".codex/config.toml": _codex_config},
        redirect=("CODEX_HOME", ".codex"),
        login_required=True,
    ),
    "agy": HomeProfile(
        "agy",
        # agy (1.5.24+) writes its OAuth token (JSON) here when it has no D-Bus
        # session bus, i.e. after a file login into AGY_HOME (#207).
        credentials=(".gemini/antigravity-cli/antigravity-oauth-token",),
        templates={".gemini/antigravity-cli/settings.json": _agy_settings},
        # Executables agy installs itself (agentapi, ...); copied, not shared,
        # so a run cannot change the next run's copy.
        kept_trees=(".gemini/antigravity-cli/bin",),
        home_variable="AGY_HOME",
        login_required=True,
    ),
}


def home_profile(name: Optional[str]) -> Optional[HomeProfile]:
    return PROFILES.get(name) if name else None


# --- descriptor helpers -----------------------------------------------------

def _parts(relative: str) -> Tuple[str, ...]:
    pure = PurePosixPath(relative)
    if not pure.parts or pure.is_absolute() or any(p in ("", ".", "..") for p in pure.parts):
        raise AgentHomeError(f"invalid home path: {relative!r}")
    return pure.parts


def _open_root(path: Path, *, follow: bool) -> int:
    flags = _DIRECTORY if not follow else (os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    return os.open(os.fspath(path), flags)


def _walk_parent(root: int, parts: Tuple[str, ...], *, create: bool) -> Optional[int]:
    """fd of the directory holding ``parts[-1]`` below ``root``, never
    through a link; None when a component is missing (and not created) or
    is not a plain directory."""
    current = os.dup(root)
    for part in parts[:-1]:
        try:
            child = os.open(part, _DIRECTORY, dir_fd=current)
        except FileNotFoundError:
            if not create:
                os.close(current)
                return None
            try:
                os.mkdir(part, 0o700, dir_fd=current)
                child = os.open(part, _DIRECTORY, dir_fd=current)
            except OSError:
                os.close(current)
                return None
        except OSError:
            os.close(current)
            return None
        os.close(current)
        current = child
    return current


def read_home_file(home: Path, relative: str, *, max_bytes: int) -> Optional[bytes]:
    """``home/relative`` when it is a regular file of at most ``max_bytes``
    reached without following a link below ``home``; else None."""
    parts = _parts(relative)
    try:
        root = _open_root(home, follow=True)
    except OSError:
        return None
    try:
        parent = _walk_parent(root, parts, create=False)
    finally:
        os.close(root)
    if parent is None:
        return None
    try:
        try:
            before = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        except OSError:
            return None
        if not stat.S_ISREG(before.st_mode) or before.st_size > max_bytes:
            return None
        try:
            descriptor = os.open(parts[-1], _FILE, dir_fd=parent)
        except OSError:
            return None
    finally:
        os.close(parent)
    try:
        current = os.fstat(descriptor)
        if (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino):
            return None
        data = b""
        while len(data) <= max_bytes:
            chunk = os.read(descriptor, max_bytes + 1 - len(data))
            if not chunk:
                break
            data += chunk
        return None if len(data) > max_bytes else data
    except OSError:
        return None
    finally:
        os.close(descriptor)


def write_home_file(
    home: Path, relative: str, content: bytes, *, mode: int = 0o600, create_dirs: bool = True,
) -> bool:
    """Write ``home/relative`` atomically, never through a link. Replaces
    only a regular file or nothing; False (nothing written) when the entry
    or a directory on the way is something else."""
    parts = _parts(relative)
    root = _open_root(home, follow=True)
    try:
        parent = _walk_parent(root, parts, create=create_dirs)
    finally:
        os.close(root)
    if parent is None:
        return False
    try:
        try:
            existing = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(existing.st_mode):
                return False
        except FileNotFoundError:
            pass
        temporary = f".virtuoso-{uuid.uuid4().hex}.tmp"
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600, dir_fd=parent,
        )
        try:
            os.fchmod(descriptor, mode)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=parent)
            except OSError:
                pass
            raise
        return True
    finally:
        os.close(parent)


def _copy_tree(source_home: Path, relative: str, target_home: Path) -> None:
    """Copy the directory ``source_home/relative`` (regular files and
    directories only, no link followed or copied, bounded) to the same
    place in ``target_home``."""
    total = 0
    parts = _parts(relative)
    try:
        root = _open_root(source_home, follow=True)
    except OSError:
        return
    try:
        parent = _walk_parent(root, parts + ("x",), create=False)
    finally:
        os.close(root)
    if parent is None:
        return
    try:
        for directory, _, files, directory_fd in os.fwalk(dir_fd=parent, follow_symlinks=False):
            base = PurePosixPath(relative) / directory
            for name in files:
                try:
                    status = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(status.st_mode):
                    continue
                total += status.st_size
                if total > MAX_KEPT_TREE_BYTES:
                    raise AgentHomeError(f"{relative} is larger than the run home allows")
                try:
                    descriptor = os.open(name, _FILE, dir_fd=directory_fd)
                except OSError:
                    continue
                with os.fdopen(descriptor, "rb") as handle:
                    content = handle.read(status.st_size + 1)
                write_home_file(target_home, str(base / name), content, mode=stat.S_IMODE(status.st_mode) & 0o700)
    finally:
        os.close(parent)


def _digest(content: Optional[bytes]) -> Optional[str]:
    return hashlib.sha256(content).hexdigest() if content is not None else None


def _flock(path: Path, *, blocking: bool = True) -> Optional[int]:
    descriptor = os.open(os.fspath(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        os.close(descriptor)
        return None
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _remove_tree(path: Path) -> None:
    try:
        status = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(status.st_mode):
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            os.unlink(path)
        except OSError:
            pass


# --- run homes --------------------------------------------------------------

def _persistent_location(
    profile: HomeProfile, relative: str, environment: Mapping[str, str]
) -> Tuple[Path, str]:
    """(directory, path in it) where ``relative`` lives persistently."""
    home = Path(environment["HOME"])
    if profile.home_variable is not None and environment.get(profile.home_variable):
        home = Path(environment[profile.home_variable])
    if profile.redirect is not None:
        variable, prefix = profile.redirect
        redirected = environment.get(variable)
        if redirected and (relative == prefix or relative.startswith(prefix + "/")):
            return Path(redirected), relative[len(prefix) + 1:]
    return home, relative


def _is_credential_file(home: Path, relative: str) -> bool:
    """``home/relative`` is a regular file of at most MAX_CREDENTIAL_BYTES
    reached without following a link below ``home``; its content is not read."""
    parts = _parts(relative)
    try:
        root = _open_root(home, follow=True)
    except OSError:
        return False
    try:
        parent = _walk_parent(root, parts, create=False)
    finally:
        os.close(root)
    if parent is None:
        return False
    try:
        status = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
    except OSError:
        return False
    finally:
        os.close(parent)
    return stat.S_ISREG(status.st_mode) and status.st_size <= MAX_CREDENTIAL_BYTES


def login_source(profile: HomeProfile, environment: Mapping[str, str]) -> Optional[str]:
    """Where a run of ``profile`` would get its login from: ``"environment"``,
    the credential path (relative to the persistent home) or None. Only
    names and file types are looked at, never a value."""
    if any(environment.get(name) for name in LOGIN_VARIABLES):
        return "environment"
    if not environment.get("HOME"):
        return None
    for relative in profile.credentials:
        directory, path = _persistent_location(profile, relative, environment)
        if _is_credential_file(directory, path):
            return relative
    return None


def require_login(profile: HomeProfile, environment: Mapping[str, str]) -> None:
    """Raise AgentCredentialsMissing when ``profile`` needs a login and none exists."""
    if not profile.login_required or login_source(profile, environment) is not None:
        return
    expected = ", ".join(
        str(directory / path)
        for directory, path in (
            _persistent_location(profile, relative, environment)
            for relative in profile.credentials
        )
    )
    raise AgentCredentialsMissing(
        f"{profile.name} has no login for its run home: no credential file at {expected} "
        f"and no login variable in the agent environment (a keyring-stored login does not "
        f"reach the run home; see docs/architecture/agent-integration.md)"
    )


def _write_back(
    run: Path, profile: HomeProfile, environment: Mapping[str, str],
    started: Mapping[str, Optional[str]],
) -> List[str]:
    """Credentials of ``run`` that changed since it started and are JSON,
    written to the persistent home; returns their paths."""
    written = []
    for relative in profile.credentials:
        content = read_home_file(run, relative, max_bytes=MAX_CREDENTIAL_BYTES)
        if content is None or _digest(content) == started.get(relative):
            continue
        try:
            json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        directory, path = _persistent_location(profile, relative, environment)
        try:
            if write_home_file(directory, path, content):
                written.append(relative)
        except OSError:
            continue
    return written


class RunHome:
    """One run's home. ``environment_overrides`` go into the agent's
    environment; ``finish`` (idempotent) writes the login back and removes
    the home."""

    def __init__(
        self, path: Path, profile: HomeProfile, lock_path: Path, run_lock: Path,
        run_lock_fd: int, started: Dict[str, Optional[str]], environment: Mapping[str, str],
    ) -> None:
        self.path = path
        self.profile = profile
        self._lock_path = lock_path
        self._run_lock = run_lock
        self._run_lock_fd = run_lock_fd
        self._started = started
        self._environment = dict(environment)
        self.finished = False

    def environment_overrides(self) -> Dict[str, str]:
        overrides = {"HOME": str(self.path)}
        if self.profile.home_variable is not None and self._environment.get(
            self.profile.home_variable
        ):
            overrides[self.profile.home_variable] = str(self.path)
        if self.profile.redirect is not None:
            variable, prefix = self.profile.redirect
            if self._environment.get(variable):
                overrides[variable] = str(self.path / prefix)
        return overrides

    @classmethod
    def open(
        cls, runs_root: Path, profile: HomeProfile, environment: Mapping[str, str],
        workspace: Optional[Path] = None,
    ) -> "RunHome":
        if not environment.get("HOME"):
            raise AgentHomeError("agent environment has no HOME")
        require_login(profile, environment)
        runs_root = Path(runs_root)
        try:
            runs_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            runs = runs_root / RUNS
            runs.mkdir(mode=0o700, exist_ok=True)
            for directory in (runs_root, runs):
                status = os.lstat(directory)
                if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.geteuid():
                    raise AgentHomeError(f"{directory} is not a directory owned by Virtuoso")
                os.chmod(directory, 0o700)
            lock_path = runs_root / f".{profile.name}.lock"
            cli_lock = _flock(lock_path)
        except AgentHomeError:
            raise
        except OSError as error:
            raise AgentHomeError(f"cannot prepare the run homes root: {error.strerror}") from error
        assert cli_lock is not None
        try:
            clean_stale_runs(runs_root, profile, environment)
            name = f"{profile.name}-{uuid.uuid4().hex}"
            run_lock = runs / f"{name}.lock"
            run_lock_fd = os.open(
                os.fspath(run_lock),
                os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
            )
            fcntl.flock(run_lock_fd, fcntl.LOCK_EX)
            path = runs / name
            try:
                os.mkdir(path, 0o700)
                started: Dict[str, Optional[str]] = {}
                for relative in profile.credentials:
                    directory, source = _persistent_location(profile, relative, environment)
                    content = read_home_file(directory, source, max_bytes=MAX_CREDENTIAL_BYTES)
                    started[relative] = _digest(content)
                    if content is not None:
                        write_home_file(path, relative, content)
                os.write(run_lock_fd, json.dumps(started).encode("utf-8"))
                for relative, render in profile.templates.items():
                    directory, source = _persistent_location(profile, relative, environment)
                    existing = read_home_file(directory, source, max_bytes=MAX_TEMPLATE_SOURCE_BYTES)
                    write_home_file(path, relative, render(existing, workspace))
                for relative in profile.kept_trees:
                    directory, source = _persistent_location(profile, relative, environment)
                    _copy_tree(directory, source, path)
            except BaseException:
                _remove_tree(path)
                try:
                    os.unlink(run_lock)
                except OSError:
                    pass
                os.close(run_lock_fd)
                raise
            return cls(path, profile, lock_path, run_lock, run_lock_fd, started, environment)
        except AgentHomeError:
            raise
        except OSError as error:
            raise AgentHomeError(f"cannot prepare a run home: {error.strerror or error}") from error
        finally:
            os.close(cli_lock)

    def finish(self) -> List[str]:
        if self.finished:
            return []
        self.finished = True
        cli_lock = _flock(self._lock_path)
        try:
            try:
                return _write_back(self.path, self.profile, self._environment, self._started)
            finally:
                _remove_tree(self.path)
                try:
                    os.unlink(self._run_lock)
                except FileNotFoundError:
                    pass
                os.close(self._run_lock_fd)
        finally:
            if cli_lock is not None:
                os.close(cli_lock)

    def __enter__(self) -> "RunHome":
        return self

    def __exit__(self, *exc) -> None:
        self.finish()


def clean_stale_runs(
    runs_root: Path, profile: HomeProfile, environment: Mapping[str, str]
) -> List[str]:
    """Run homes of ``profile`` whose owner is gone (their lock is free):
    their login written back when it changed in that run, then removed. The
    caller holds the CLI's lock. Returns the names removed."""
    runs = Path(runs_root) / RUNS
    removed: List[str] = []
    if not runs.is_dir():
        return removed
    prefix = f"{profile.name}-"
    for entry in sorted(os.listdir(runs)):
        if not entry.startswith(prefix):
            continue
        if entry.endswith(".lock"):
            if os.path.lexists(runs / entry[: -len(".lock")]):
                continue
            descriptor = _try_lock(runs / entry)
            if descriptor is not None:
                try:
                    os.unlink(runs / entry)
                except OSError:
                    pass
                os.close(descriptor)
            continue
        lock = runs / f"{entry}.lock"
        descriptor = _try_lock(lock)
        if descriptor is None and os.path.lexists(lock):
            continue  # its run is alive
        try:
            started = {}
            if descriptor is not None:
                try:
                    started = json.loads(os.read(descriptor, 64 * 1024).decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError, OSError):
                    started = {}
            run = runs / entry
            status = os.lstat(run)
            if stat.S_ISDIR(status.st_mode) and isinstance(started, dict) and started:
                # Without the record of how it started, a stale login is not
                # written back: it could be older than the persistent one.
                _write_back(run, profile, environment, started)
            _remove_tree(run)
            try:
                os.unlink(lock)
            except FileNotFoundError:
                pass
            removed.append(entry)
        except OSError:
            continue
        finally:
            if descriptor is not None:
                os.close(descriptor)
    return removed


def _try_lock(path: Path) -> Optional[int]:
    try:
        descriptor = os.open(os.fspath(path), os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    return descriptor


__all__ = [
    "AGENT_CREDENTIALS_MISSING", "AgentCredentialsMissing", "AgentHomeError", "HomeProfile",
    "LOGIN_VARIABLES", "PROFILES", "RunHome", "agy_settings", "clean_stale_runs",
    "home_profile", "login_source", "read_home_file", "require_login", "write_home_file",
]
