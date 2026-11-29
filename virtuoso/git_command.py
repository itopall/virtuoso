"""The one place where Virtuoso builds and starts its own git commands.

Every git process Virtuoso starts takes its argv from ``git_argv`` and its
environment from ``git_environment`` (``run_git`` does both for a
``ProcessRunner``). A test scans the code for any other git argv
(tests/test_git_command_usage.py).

What a git started here never does, whatever the repository says:

* run a hook (``core.hooksPath=/dev/null``) or an fsmonitor
  (``core.fsmonitor=false``). Repository hooks never run. The one exception
  (25F.3C) is remote delivery's push when the operator turned on
  ``VIRTUOSO_PREPUSH_HOOKS=required``: that push alone runs with an
  operator-installed, SHA-pinned directory outside every repository
  (virtuoso/remote/prepush_hooks.py), verified before each push;
* run a textconv or external diff driver (``diff``, ``show`` and ``log`` get
  ``--no-textconv --no-ext-diff``; ``GIT_EXTERNAL_DIFF`` is not inherited);
* run a credential helper, ssh command or askpass program from a config file
  (``credential.helper=`` clears them, ``core.sshCommand=ssh``,
  ``core.askPass=``); remote delivery alone adds Virtuoso's own helper
  (``VIRTUOSO_GIT_CREDENTIAL_HELPER``);
* sign with a configured gpg program (``commit.gpgSign=false``,
  ``tag.gpgSign=false``);
* read the system config (``GIT_CONFIG_NOSYSTEM=1``) or the operator's
  global config: ``GIT_CONFIG_GLOBAL`` names a file Virtuoso writes, holding
  only a fallback commit identity (``VIRTUOSO_GIT_USER_NAME``/``_EMAIL``,
  default ``Virtuoso <virtuoso@localhost>``); a repository's own ``user.*``
  still wins over it;
* inherit ``GIT_*`` variables (other than the ones set here) or
  ``SSLKEYLOGFILE``;
* use a transport outside the allowlist (default ``https`` and ``ssh``; a
  caller that needs a local path passes ``file``; ``ext`` never), and that
  binds the fetches git starts on its own too;
* run in a repository whose config uses ``include``/``includeIf``,
  defines a filter/merge/diff command driver or is a symlink: ``run_git``
  refuses it (fail closed) before git starts.

The settings travel as ``GIT_CONFIG_COUNT``/``KEY_n``/``VALUE_n`` (git
>= 2.31; ``GIT_CONFIG_GLOBAL`` needs 2.32), which git treats like ``-c`` on
the command line: a repository's own config cannot override them, and git
passes them to every git it starts.

Not closed here (ADR 0029): a config changed between the include check
and the git run. The agent box keeps an agent from writing the project's
shared ``.git`` config.
"""

import atexit
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple, Union

PathLike = Union[str, Path]

KNOWN_PROTOCOLS = ("ext", "fd", "file", "git", "http", "https", "ssh")
DEFAULT_PROTOCOLS = ("https", "ssh")
DEFAULT_USER_NAME = "Virtuoso"
DEFAULT_USER_EMAIL = "virtuoso@localhost"
DEFAULT_CREDENTIAL_HELPER = (
    "/usr/share/doc/git/contrib/credential/libsecret/git-credential-libsecret"
)
_SAFE_HELPER_PATH = re.compile(r"/[A-Za-z0-9._+/-]+")
_PATCH_COMMANDS = frozenset({"diff", "show", "log"})
_PATCH_OPTIONS = ("--no-textconv", "--no-ext-diff")
# Subcommands that do not use the repository around their working directory.
_NO_REPOSITORY_COMMANDS = frozenset({"init", "clone", "version", "--version"})

# Kept from the parent environment; every other GIT_* variable is dropped.
KEPT_GIT_ENVIRONMENT = frozenset()
REMOVED_ENVIRONMENT = frozenset({"SSLKEYLOGFILE"})
FORCED_ENVIRONMENT = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_PROTOCOL_FROM_USER": "0",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
}

BASE_CONFIG: Tuple[Tuple[str, str], ...] = (
    ("core.hooksPath", os.devnull),
    ("core.fsmonitor", "false"),
    ("credential.helper", ""),
    ("core.sshCommand", "ssh"),
    ("core.askPass", ""),
    ("commit.gpgSign", "false"),
    ("tag.gpgSign", "false"),
)


class GitConfigRefused(subprocess.SubprocessError):
    """The repository's config is one Virtuoso does not run git against."""

    def __init__(self, code: str, path: Optional[Path] = None):
        super().__init__(code)
        self.code = code
        self.path = path


def git_executable() -> str:
    return shutil.which("git") or "git"


def _identity_value(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value or any(ord(character) < 32 for character in value):
        return default
    return value


def _quoted(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def identity_config_text() -> bytes:
    name = _identity_value("VIRTUOSO_GIT_USER_NAME", DEFAULT_USER_NAME)
    email = _identity_value("VIRTUOSO_GIT_USER_EMAIL", DEFAULT_USER_EMAIL)
    return f"[user]\n\tname = {_quoted(name)}\n\temail = {_quoted(email)}\n".encode("utf-8")


_global_lock = threading.Lock()
_global_directory: Optional[str] = None
_cleanup_registered = False


def _remove_global_directory() -> None:
    if _global_directory is not None:
        shutil.rmtree(_global_directory, ignore_errors=True)


def global_config_path() -> str:
    """The file git reads as its global config: Virtuoso's fallback identity
    and nothing else. Rewritten whenever it is not exactly that; os.devnull
    when it cannot be written (git then has no fallback identity)."""
    global _global_directory, _cleanup_registered
    expected = identity_config_text()
    with _global_lock:
        try:
            if _global_directory is None or not os.path.isdir(_global_directory):
                _global_directory = tempfile.mkdtemp(prefix="virtuoso-git-")
            path = os.path.join(_global_directory, "config")
            try:
                info = os.lstat(path)
                if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() \
                        and info.st_size == len(expected):
                    with open(path, "rb") as handle:
                        if handle.read(len(expected) + 1) == expected:
                            return path
            except FileNotFoundError:
                pass
            temporary = os.path.join(_global_directory, f".config.{os.getpid()}.{threading.get_ident()}")
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(expected)
            os.replace(temporary, path)
            if not _cleanup_registered:
                atexit.register(_remove_global_directory)
                _cleanup_registered = True
            return path
        except OSError:
            return os.devnull


def credential_helper() -> Optional[str]:
    """Virtuoso's credential helper for remote delivery: an absolute path to
    an executable file (``VIRTUOSO_GIT_CREDENTIAL_HELPER``, default git's
    libsecret helper), or None. Never a ``!command`` or a name on PATH."""
    value = os.environ.get("VIRTUOSO_GIT_CREDENTIAL_HELPER", DEFAULT_CREDENTIAL_HELPER).strip()
    if not value or not _SAFE_HELPER_PATH.fullmatch(value) or "/../" in f"{value}/":
        return None
    path = Path(value)
    if not path.is_file() or not os.access(path, os.X_OK):
        return None
    return value


def protocol_config(allowed: Sequence[str] = DEFAULT_PROTOCOLS) -> List[Tuple[str, str]]:
    allowed = tuple(allowed)
    if not all(isinstance(item, str) and item.isalnum() and item.islower() for item in allowed):
        raise ValueError("allowed protocols must be lower-case protocol names")
    if "ext" in allowed:
        raise ValueError("the ext transport runs commands and is never allowed")
    config = [("protocol.allow", "never")]
    for name in sorted(set(KNOWN_PROTOCOLS) | set(allowed)):
        config.append((f"protocol.{name}.allow", "always" if name in allowed else "never"))
    return config


def _checked_hooks_path(hooks_path: str) -> str:
    """os.devnull, or an absolute directory a caller verified (25F.3C: remote
    delivery's operator-pinned pre-push directory). Never a relative path."""
    if hooks_path == os.devnull:
        return hooks_path
    if (not isinstance(hooks_path, str) or not os.path.isabs(hooks_path)
            or os.path.normpath(hooks_path) != hooks_path):
        raise ValueError("hooks_path must be os.devnull or a normalized absolute directory")
    return hooks_path


def hardening_config(
    *, protocols: Sequence[str] = DEFAULT_PROTOCOLS, credentials: bool = False,
    hooks_path: str = os.devnull,
) -> List[Tuple[str, str]]:
    hooks_path = _checked_hooks_path(hooks_path)
    config = [(key, hooks_path if key == "core.hooksPath" else value) for key, value in BASE_CONFIG]
    if credentials:
        helper = credential_helper()
        if helper:
            config.append(("credential.helper", helper))
    config += protocol_config(protocols)
    return config


def git_environment(
    base: Optional[Mapping[str, str]] = None,
    *,
    protocols: Sequence[str] = DEFAULT_PROTOCOLS,
    credentials: bool = False,
    hooks_path: str = os.devnull,
) -> Dict[str, str]:
    """The whole environment of a git process (pass with
    ``inherit_environment=False``)."""
    source = os.environ if base is None else base
    environment = {
        key: value for key, value in source.items()
        if (not key.startswith("GIT_") or key in KEPT_GIT_ENVIRONMENT)
        and key not in REMOVED_ENVIRONMENT
    }
    environment.update(FORCED_ENVIRONMENT)
    environment["GIT_CONFIG_GLOBAL"] = global_config_path()
    config = hardening_config(protocols=protocols, credentials=credentials, hooks_path=hooks_path)
    environment["GIT_CONFIG_COUNT"] = str(len(config))
    for index, (key, value) in enumerate(config):
        environment[f"GIT_CONFIG_KEY_{index}"] = key
        environment[f"GIT_CONFIG_VALUE_{index}"] = value
    return environment


_issued_lock = threading.Lock()
_issued: Dict[Tuple[str, ...], None] = {}
_ISSUED_LIMIT = 16384


def _remember(argv: List[str]) -> List[str]:
    key = tuple(os.fsdecode(item) for item in argv)
    with _issued_lock:
        _issued.pop(key, None)
        _issued[key] = None
        while len(_issued) > _ISSUED_LIMIT:
            _issued.pop(next(iter(_issued)))
    return argv


def was_issued(argv: Sequence) -> bool:
    """True when ``argv`` was built by ``git_argv`` (for the test audit)."""
    try:
        key = tuple(os.fsdecode(item) for item in argv)
    except TypeError:
        return False
    with _issued_lock:
        return key in _issued


def git_argv(
    arguments: Sequence[PathLike],
    *,
    executable: Optional[str] = None,
    directory: Optional[PathLike] = None,
) -> List[str]:
    """argv of a git command; ``diff``/``show``/``log`` get
    ``--no-textconv --no-ext-diff``."""
    arguments = [os.fspath(item) for item in arguments]
    location = ["-C", os.fspath(directory)] if directory is not None else []
    command_index = 0
    while command_index + 1 < len(arguments) and arguments[command_index] == "-C":
        command_index += 2
    if command_index < len(arguments) and arguments[command_index] in _PATCH_COMMANDS:
        head = arguments[: command_index + 1]
        extra = [item for item in _PATCH_OPTIONS if item not in arguments]
        arguments = [*head, *extra, *arguments[command_index + 1:]]
    return _remember([executable or "git", *location, *arguments])


# --- repository config check ------------------------------------------------

_config_cache_lock = threading.Lock()
_config_cache: Dict[Tuple[str, int, int, int, int], Optional[str]] = {}


def _read_pointer(path: Path) -> Optional[str]:
    try:
        content = path.read_text(encoding="utf-8", errors="strict").strip()
    except (OSError, UnicodeError):
        return None
    return content or None


def _git_directory(start: Path) -> Optional[Path]:
    """The git directory git would use for ``start``, or None outside a
    repository. Follows a ``.git`` file's ``gitdir:`` line."""
    try:
        current = Path(os.path.abspath(start))
    except (OSError, ValueError):
        return None
    for candidate in (current, *current.parents):
        dot_git = candidate / ".git"
        if dot_git.is_dir():
            return dot_git
        if dot_git.is_file():
            pointer = _read_pointer(dot_git)
            if pointer is None or not pointer.startswith("gitdir:"):
                raise GitConfigRefused("git_dir_pointer_invalid", dot_git)
            target = Path(pointer[len("gitdir:"):].strip())
            return target if target.is_absolute() else (candidate / target)
        if (candidate / "HEAD").is_file() and (candidate / "objects").is_dir() \
                and (candidate / "config").exists():
            return candidate
    return None


def repository_config_files(start: PathLike) -> List[Path]:
    git_dir = _git_directory(Path(start))
    if git_dir is None:
        return []
    common = git_dir
    pointer = _read_pointer(git_dir / "commondir")
    if pointer is not None:
        common = Path(pointer) if Path(pointer).is_absolute() else git_dir / pointer
    files = [common / "config", common / "config.worktree"]
    if git_dir != common:
        files.append(git_dir / "config.worktree")
    return files


def _config_problem(path: Path, executable: str) -> Optional[str]:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return "git_config_unreadable"
    if stat.S_ISLNK(info.st_mode):
        return "git_config_symlink"
    if not stat.S_ISREG(info.st_mode):
        return "git_config_not_regular"
    key = (str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    with _config_cache_lock:
        if key in _config_cache:
            return _config_cache[key]
    environment = {
        name: value for name, value in os.environ.items()
        if not name.startswith("GIT_") and name not in REMOVED_ENVIRONMENT
    }
    environment.update(FORCED_ENVIRONMENT)
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    try:
        listed = subprocess.run(
            [executable, "config", "--file", str(path), "--no-includes", "--list", "-z"],
            env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=10, shell=False, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "git_config_unreadable"
    if listed.returncode != 0:
        problem: Optional[str] = "git_config_unreadable"
    else:
        problem = None
        for entry in listed.stdout.split(b"\0"):
            name = entry.split(b"\n", 1)[0].decode("utf-8", "replace").lower()
            if name.startswith("include.") or name.startswith("includeif."):
                problem = "git_config_include"
                break
            parts = name.split(".")
            if len(parts) >= 3:
                section, action = parts[0], parts[-1]
                if (
                    (section == "filter" and action in ("clean", "smudge", "process"))
                    or (section == "merge" and action == "driver")
                    or (section == "diff" and action == "command")
                ):
                    problem = "git_config_command"
                    break
    with _config_cache_lock:
        if len(_config_cache) > 4096:
            _config_cache.clear()
        _config_cache[key] = problem
    return problem


def check_repository_config(start: PathLike, *, executable: Optional[str] = None) -> None:
    """Raise ``GitConfigRefused`` when the repository at ``start`` has a
    config git would follow elsewhere (include, includeIf, a symlink) or one
    that cannot be read. Nothing outside a repository."""
    selected = executable or git_executable()
    for path in repository_config_files(start):
        problem = _config_problem(path, selected)
        if problem is not None:
            raise GitConfigRefused(problem, path)


def _target_directory(cwd: Optional[PathLike], arguments: Sequence[PathLike]) -> Optional[Path]:
    directory = Path(cwd) if cwd is not None else Path.cwd()
    items = [os.fspath(item) for item in arguments]
    index = 0
    while index + 1 < len(items) and items[index] == "-C":
        directory = directory / items[index + 1]
        index += 2
    if index < len(items) and items[index] in _NO_REPOSITORY_COMMANDS:
        return None
    return directory


def preflight(cwd: Optional[PathLike], arguments: Sequence[PathLike], executable: Optional[str] = None) -> None:
    """The config check for a git run in ``cwd`` with ``arguments``."""
    target = _target_directory(cwd, arguments)
    if target is not None:
        check_repository_config(target, executable=executable)


def run_git(
    process_runner,
    arguments: Sequence[PathLike],
    *,
    actor: str,
    cwd: Optional[PathLike] = None,
    executable: Optional[str] = None,
    protocols: Sequence[str] = DEFAULT_PROTOCOLS,
    credentials: bool = False,
    hooks_path: str = os.devnull,
    **kwargs,
):
    """Run git through ``process_runner`` with Virtuoso's hardening; a
    refused repository config gives a failed ExecutionResult
    (``error_type="git_config_refused"``) without starting git.
    ``hooks_path`` stays ``os.devnull`` except for remote delivery's push
    when the operator turned on its verified pre-push directory (25F.3C)."""
    from .core.models import ExecutionResult

    argv = git_argv(arguments, executable=executable)
    try:
        preflight(cwd, arguments, executable)
    except GitConfigRefused as refusal:
        return ExecutionResult(
            False, actor, None, stderr=f"{refusal.code}: {refusal.path}",
            error_type="git_config_refused",
        )
    environment = git_environment(protocols=protocols, credentials=credentials, hooks_path=hooks_path)
    return process_runner.run(
        argv, actor=actor, cwd=cwd, environment=environment,
        inherit_environment=False, **kwargs,
    )


def run_git_subprocess(
    arguments: Sequence[PathLike],
    *,
    cwd: Optional[PathLike] = None,
    protocols: Sequence[str] = DEFAULT_PROTOCOLS,
    check: bool = True,
    timeout: float = 120,
) -> subprocess.CompletedProcess:
    """``subprocess.run`` of a hardened git, for tooling outside a
    ProcessRunner. Raises ``GitConfigRefused`` or CalledProcessError."""
    preflight(cwd, arguments)
    return subprocess.run(
        git_argv(arguments), cwd=os.fspath(cwd) if cwd is not None else None,
        env=git_environment(protocols=protocols), check=check, text=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=timeout, shell=False,
    )


__all__ = [
    "DEFAULT_PROTOCOLS", "GitConfigRefused", "check_repository_config",
    "credential_helper", "git_argv", "git_environment", "git_executable",
    "hardening_config", "preflight", "protocol_config", "repository_config_files",
    "run_git", "run_git_subprocess", "was_issued",
]

