#!/usr/bin/env python3
"""Per-user Ubuntu install, upgrade, rollback and uninstall for Virtuoso Desktop V1.

Everything lives under the invoking user's home; nothing needs root:

  ${XDG_DATA_HOME:-~/.local/share}/virtuoso/
      releases/<commit12>/app      git-tracked files of one commit (git archive)
      releases/<commit12>/venv     virtualenv for that release
      releases/<commit12>/RELEASE.json
      current  -> releases/<commit12>      (switched atomically)
      previous -> releases/<older>         (target of ``rollback``)
      backups/<stamp>-<commit12>/          projects.tar.gz + manifest.json
  ${XDG_CONFIG_HOME:-~/.config}/virtuoso/virtuoso.env      0600, created once
  ${XDG_CONFIG_HOME:-~/.config}/systemd/user/virtuoso.service
  ${XDG_DATA_HOME:-~/.local/share}/applications/virtuoso-desktop.desktop

User data is never moved or rewritten. The projects root named in the env file
(or by ``--projects-root`` on first install) stays where it is; before every
install/upgrade/rollback it is archived and hashed, and after the switch it is
hashed again. Any difference stops the run with a report. ``uninstall`` removes
only installed code, the unit and the launcher; data, backups and the env file
are kept.

The service runs ``scripts/run_pilot_service.py`` (supervisor + Web). A new
install serves the control API on a Unix socket under ``$XDG_RUNTIME_DIR``: the
kernel reports each caller's UID (SO_PEERCRED) and only the installing user is
an operator (ADR 0034). Browsers cannot reach a Unix socket, so ``--web`` opts
in to loopback TCP instead; that mode has no identity proof, any local process
can call it and the browser guard only stops other web sites. An existing TCP
install keeps its env file until ``migrate-to-unix`` switches it explicitly.
"""

from __future__ import annotations

import argparse
import ctypes.util
import hashlib
import http.client
import json
import os
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence

MARKER = "# Managed by virtuoso scripts/install_desktop_user.py"
SERVICE_NAME = "virtuoso.service"
DESKTOP_NAME = "virtuoso-desktop.desktop"
AGENT_EXECUTABLES = ("claude", "codex", "agy", "git")
SYSTEM_PATH = ("/usr/local/bin", "/usr/bin", "/bin")
DEFAULT_PORT = 8000
# Desktop values the installer guarantees in the env file (ADR 0032).
DESKTOP_ENV_DEFAULTS = {
    "VIRTUOSO_AGENT_POLICY_BASELINE": "desktop",
    "VIRTUOSO_DEPLOYMENT_PROFILE": "desktop",
}
RUNTIME_IMPORTS = "import fastapi, uvicorn, multipart, PySide6.QtCore"
RUNTIME_DIRECTORY = "virtuoso"  # systemd RuntimeDirectory= under %t ($XDG_RUNTIME_DIR)
SOCKET_NAME = "control.sock"
MAX_SOCKET_PATH_BYTES = 107  # sockaddr_un.sun_path is 108 bytes including the NUL
# Env keys that select how the control API is served; migrate-to-unix replaces them.
TCP_BIND_KEYS = ("VIRTUOSO_WEB_HOST", "VIRTUOSO_WEB_PORT", "VIRTUOSO_WEB_LEGACY_TCP_PRINCIPAL")
UNIX_BIND_KEYS = ("VIRTUOSO_WEB_SOCKET", "VIRTUOSO_WEB_ALLOWED_UIDS",
                  "VIRTUOSO_WEB_ALLOW_DAEMON_UID_OPERATOR")
TCP_COMMENT = "# Loopback TCP without identity proof (needed by browsers); see RUNNING_DESKTOP.md."
UNIX_COMMENT = "# Unix socket; the kernel proves the caller's UID (ADR 0034); see RUNNING_DESKTOP.md."


class InstallError(Exception):
    """A refused or failed step; the message says what to look at."""


@dataclass(frozen=True)
class Layout:
    prefix: Path
    config_dir: Path
    unit_dir: Path
    applications_dir: Path

    @classmethod
    def for_user(cls, environ: Mapping[str, str]) -> "Layout":
        home = Path(environ.get("HOME") or Path.home())
        data = Path(environ.get("XDG_DATA_HOME") or home / ".local" / "share")
        config = Path(environ.get("XDG_CONFIG_HOME") or home / ".config")
        return cls(
            prefix=data / "virtuoso",
            config_dir=config / "virtuoso",
            unit_dir=config / "systemd" / "user",
            applications_dir=data / "applications",
        )

    releases = property(lambda self: self.prefix / "releases")
    current = property(lambda self: self.prefix / "current")
    previous = property(lambda self: self.prefix / "previous")
    backups = property(lambda self: self.prefix / "backups")
    env_file = property(lambda self: self.config_dir / "virtuoso.env")
    unit_file = property(lambda self: self.unit_dir / SERVICE_NAME)
    desktop_file = property(lambda self: self.applications_dir / DESKTOP_NAME)
    default_projects_root = property(lambda self: self.prefix / "projects")


def log(message: str) -> None:
    print(f"[virtuoso-install] {message}", flush=True)


def run(command: Sequence[str], *, cwd: Optional[Path] = None, check: bool = True,
        env: Optional[Mapping[str, str]] = None) -> subprocess.CompletedProcess:
    result = subprocess.run(
        list(command), cwd=cwd, env=None if env is None else dict(env),
        capture_output=True, text=True, check=False,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-800:]
        raise InstallError(f"{shlex.join(command)} failed ({result.returncode}): {detail}")
    return result


def make_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)


# --------------------------------------------------------------------------- checks

def prerequisite_report(python: str) -> List[str]:
    """Problems that block an install; empty when the host is ready."""
    problems = []
    version = run([python, "-c", "import sys;print(sys.version_info[:2] >= (3, 10))"], check=False)
    if version.stdout.strip() != "True":
        problems.append(f"{python} must be Python 3.10 or newer")
    if run([python, "-c", "import ensurepip, venv"], check=False).returncode != 0:
        problems.append("Python venv support is missing: sudo apt-get install -y python3-venv")
    if shutil.which("git") is None:
        problems.append("git is missing: sudo apt-get install -y git")
    return problems


def prerequisite_warnings() -> List[str]:
    warnings = []
    if ctypes.util.find_library("xcb-cursor") is None:
        warnings.append("libxcb-cursor0 not found; the desktop app may not start on X11: "
                        "sudo apt-get install -y libxcb-cursor0")
    if shutil.which("bwrap") is None:
        warnings.append("bubblewrap not found; sandboxed validation is unavailable: "
                        "sudo apt-get install -y bubblewrap")
    if shutil.which("claude") is None:
        warnings.append("Claude Code CLI ('claude') is not on PATH; Claude tasks cannot run")
    return warnings


# --------------------------------------------------------------------------- env file

def parse_env_file(path: Path) -> Dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def agent_path(environ: Mapping[str, str]) -> str:
    """Directories of the agent CLIs found on the installing user's PATH, then system dirs."""
    directories: List[str] = []
    for name in AGENT_EXECUTABLES:
        found = shutil.which(name, path=environ.get("PATH", ""))
        if found:
            directory = str(Path(found).parent)
            if directory not in directories:
                directories.append(directory)
    for directory in SYSTEM_PATH:
        if directory not in directories:
            directories.append(directory)
    return ":".join(directories)


def runtime_socket_path(environ: Mapping[str, str]) -> Path:
    """The socket inside the service's RuntimeDirectory (%t/virtuoso for a user unit)."""
    runtime = environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if not Path(runtime).is_absolute():
        raise InstallError(f"XDG_RUNTIME_DIR must be an absolute path, got {runtime!r}")
    path = Path(runtime) / RUNTIME_DIRECTORY / SOCKET_NAME
    if len(os.fsencode(path)) > MAX_SOCKET_PATH_BYTES:
        raise InstallError(f"control socket path {path} is longer than the {MAX_SOCKET_PATH_BYTES} "
                           "bytes a Unix socket allows; use a shorter XDG_RUNTIME_DIR or --web")
    return path


def unix_bind_values(environ: Mapping[str, str]) -> Dict[str, str]:
    # The service, the operator and interactive agents share this UID on a
    # single-operator desktop host, so the daemon UID must be allowed as an
    # operator; on a shared host this needs a dedicated service user (ADR 0034).
    return {
        "VIRTUOSO_WEB_BIND": "unix",
        "VIRTUOSO_WEB_SOCKET": str(runtime_socket_path(environ)),
        "VIRTUOSO_WEB_ALLOWED_UIDS": str(os.getuid()),
        "VIRTUOSO_WEB_ALLOW_DAEMON_UID_OPERATOR": "true",
    }


def tcp_bind_values(port: Optional[int]) -> Dict[str, str]:
    return {
        "VIRTUOSO_WEB_BIND": "tcp",
        "VIRTUOSO_WEB_HOST": "127.0.0.1",
        "VIRTUOSO_WEB_PORT": str(port or DEFAULT_PORT),
        "VIRTUOSO_WEB_LEGACY_TCP_PRINCIPAL": "true",
    }


def web_bind(values: Mapping[str, str]) -> str:
    return values.get("VIRTUOSO_WEB_BIND", "tcp") or "tcp"


def ensure_env_file(layout: Layout, *, projects_root: Optional[Path], port: Optional[int],
                    environ: Mapping[str, str], web: bool = False) -> Dict[str, str]:
    """Create the env file once (0600); afterwards only read it and check it agrees."""
    if layout.env_file.exists():
        if layout.env_file.is_symlink() or not layout.env_file.is_file():
            raise InstallError(f"{layout.env_file} must be a regular file")
        mode = stat.S_IMODE(layout.env_file.stat().st_mode)
        if mode & 0o077:
            os.chmod(layout.env_file, 0o600)
            log(f"tightened {layout.env_file} from {oct(mode)} to 0o600")
        values = parse_env_file(layout.env_file)
        configured = values.get("VIRTUOSO_PROJECTS_ROOT")
        if not configured:
            raise InstallError(f"{layout.env_file} has no VIRTUOSO_PROJECTS_ROOT")
        if projects_root is not None and Path(configured).resolve() != projects_root.resolve():
            raise InstallError(
                f"--projects-root {projects_root} differs from VIRTUOSO_PROJECTS_ROOT={configured} "
                f"in {layout.env_file}; edit the env file deliberately instead"
            )
        if web and web_bind(values) != "tcp":
            raise InstallError(f"--web asks for TCP but {layout.env_file} serves a Unix socket; "
                               "edit the env file deliberately instead")
        if port is not None and web_bind(values) != "tcp":
            raise InstallError(f"--port applies only to TCP; {layout.env_file} serves a Unix socket")
        if port is not None and str(port) != values.get("VIRTUOSO_WEB_PORT", str(DEFAULT_PORT)):
            raise InstallError(f"--port {port} differs from {layout.env_file}; edit it deliberately")
        missing = {key: value for key, value in DESKTOP_ENV_DEFAULTS.items() if key not in values}
        if missing:
            # Older env files predate these keys; the service still got them from the
            # unit, but preflight read the default. Append only, never overwrite (ADR 0032).
            ends_with_newline = layout.env_file.read_bytes().endswith(b"\n")
            text = ("" if ends_with_newline else "\n") + "".join(
                f"{key}={value}\n" for key, value in missing.items()
            )
            descriptor = os.open(layout.env_file, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(text)
            values.update(missing)
            log(f"added missing {', '.join(missing)} to {layout.env_file}")
        log(f"keeping existing {layout.env_file}")
        return values
    root = (projects_root or layout.default_projects_root).expanduser().resolve()
    path_value = agent_path(environ)
    if port is not None and not web:
        raise InstallError("--port applies only to TCP; add --web to serve the Web UI on loopback TCP")
    values = {
        "VIRTUOSO_PROJECTS_ROOT": str(root),
        **(tcp_bind_values(port) if web else unix_bind_values(environ)),
        "PATH": path_value,
        "VIRTUOSO_AGENT_PATH": path_value,
        "VIRTUOSO_WORKSPACE_MODE": "worktree",
        **DESKTOP_ENV_DEFAULTS,
    }
    for key, value in values.items():
        if "\n" in value or value != value.strip():
            raise InstallError(f"refusing to write unsafe value for {key}")
    body = "\n".join(
        [MARKER, "# Created once by the installer and never overwritten; edit by hand.",
         TCP_COMMENT if web else UNIX_COMMENT]
        + [f"{key}={value}" for key, value in values.items()]
    ) + "\n"
    make_private_dir(layout.config_dir)
    descriptor = os.open(layout.env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(body)
    log(f"created {layout.env_file}")
    return values


# --------------------------------------------------------------------------- data safety

def manifest(root: Path) -> Dict[str, str]:
    """sha256 of every regular file and the target of every symlink below ``root``."""
    entries: Dict[str, str] = {}
    if not root.exists():
        return entries
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames) + [d for d in dirnames if (Path(directory) / d).is_symlink()]:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                entries[relative] = "symlink:" + os.readlink(path)
            elif path.is_file():
                digest = hashlib.sha256()
                with path.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1 << 20), b""):
                        digest.update(chunk)
                entries[relative] = "sha256:" + digest.hexdigest()
    return entries


def manifest_difference(before: Mapping[str, str], after: Mapping[str, str]) -> List[str]:
    lines = []
    for key in sorted(set(before) | set(after)):
        if key not in after:
            lines.append(f"missing: {key}")
        elif key not in before:
            lines.append(f"added: {key}")
        elif before[key] != after[key]:
            lines.append(f"changed: {key}")
    return lines


def backup_projects(layout: Layout, projects_root: Path, label: str) -> Optional[Path]:
    if not projects_root.exists():
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    destination = layout.backups / f"{stamp}-{label}"
    make_private_dir(layout.backups)
    destination.mkdir(mode=0o700)  # never reuse (and overwrite) an existing backup
    entries = manifest(projects_root)
    with tarfile.open(destination / "projects.tar.gz", "w:gz") as archive:
        archive.add(projects_root, arcname=projects_root.name, recursive=True)
    (destination / "manifest.json").write_text(json.dumps({
        "schema_version": 1,
        "projects_root": str(projects_root),
        "created_at": stamp,
        "files": entries,
    }, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    for path in (destination / "projects.tar.gz", destination / "manifest.json"):
        os.chmod(path, 0o600)
    log(f"backed up {projects_root} ({len(entries)} files) to {destination}")
    return destination


def verify_backup(backup: Optional[Path], projects_root: Path) -> None:
    if backup is None:
        return
    recorded = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))["files"]
    difference = manifest_difference(recorded, manifest(projects_root))
    if difference:
        raise InstallError(
            "projects root changed during the install; stopped without starting the service. "
            f"Backup: {backup}. Differences:\n  " + "\n  ".join(difference[:50])
        )
    log(f"verified {len(recorded)} files under {projects_root} are unchanged")


# --------------------------------------------------------------------------- releases

def resolve_commit(source: Path, ref: str) -> str:
    return run(["git", "-C", str(source), "rev-parse", "--verify", f"{ref}^{{commit}}"]).stdout.strip()


def dependency_install_command(python: Path, app: Path) -> List[str]:
    """pip command for the release venv, pinned to the versions CI tested.

    requirements.txt / requirements-desktop.txt only give ranges, so pip would
    pick the newest release in each range; requirements-ci.txt holds the exact
    set the production-tests workflow runs against (#182, #204). It is passed as
    a constraints file: it pins versions without installing the CI-only tools
    (ruff, pyright, coverage) it also lists. A commit older than that file
    falls back to the ranges, with a warning.
    """
    command = [str(python), "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
               "-r", str(app / "requirements.txt"),
               "-r", str(app / "requirements-desktop.txt")]
    constraints = app / "requirements-ci.txt"
    if constraints.is_file():
        command += ["-c", str(constraints)]
    else:
        log(f"warning: {constraints.name} missing in this commit; installing unpinned "
            "dependency ranges that CI did not test")
    return command


def build_release(layout: Layout, source: Path, commit: str, *, python: str, offline: bool,
                  env_values: Mapping[str, str]) -> Path:
    version = commit[:12]
    release = layout.releases / version
    if release.exists():
        recorded = json.loads((release / "RELEASE.json").read_text(encoding="utf-8"))
        if recorded.get("commit") != commit:
            raise InstallError(f"{release} belongs to commit {recorded.get('commit')}")
        log(f"release {version} already built; reusing it")
        verify_release(release, env_values)
        return release
    make_private_dir(layout.releases)
    staging = Path(tempfile.mkdtemp(prefix=f".staging-{version}-", dir=layout.releases))
    try:
        archive_path = staging / "source.tar"
        run(["git", "-C", str(source), "archive", "--format=tar", "-o", str(archive_path), commit])
        with tarfile.open(archive_path) as archive:
            archive.extractall(staging / "app", filter="data")
        archive_path.unlink()
        venv_command = [python, "-m", "venv"]
        if offline:
            venv_command.append("--system-site-packages")
        run(venv_command + [str(staging / "venv")])
        if not offline:
            log("installing Python dependencies into the release venv (network)")
            run(dependency_install_command(staging / "venv" / "bin" / "python", staging / "app"))
        (staging / "RELEASE.json").write_text(json.dumps({
            "schema_version": 1,
            "commit": commit,
            "version": version,
            "source": str(source),
            "offline_venv": offline,
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }, indent=1) + "\n", encoding="utf-8")
        verify_release(staging, env_values)
        os.rename(staging, release)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    log(f"built release {version}")
    return release


def verify_release(release: Path, env_values: Mapping[str, str]) -> None:
    """Import the runtime deps and load the configured settings with the release's Python."""
    python = str(release / "venv" / "bin" / "python")
    app = release / "app"
    environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(Path.home()),
                   "QT_QPA_PLATFORM": "offscreen"}
    run([python, "-c", RUNTIME_IMPORTS], cwd=app, env=environment)
    settings_env = dict(env_values, VIRTUOSO_REPOSITORY_ROOT=str(app))
    run([python, "-c",
         "import json,sys;from virtuoso.configuration import Settings;"
         "Settings.from_environment(json.loads(sys.argv[1]))", json.dumps(settings_env)],
        cwd=app, env=environment)


def point(link: Path, target: Path) -> None:
    """Atomically make ``link`` a symlink to ``target``."""
    temporary = link.with_name(f".{link.name}.{os.getpid()}")
    if temporary.is_symlink() or temporary.exists():
        temporary.unlink()
    os.symlink(target, temporary)
    os.replace(temporary, link)


def switch_current(layout: Layout, release: Path) -> Optional[Path]:
    old = layout.current.resolve() if layout.current.is_symlink() else None
    if old is not None and old != release.resolve():
        point(layout.previous, old)
    point(layout.current, release)
    return old


# --------------------------------------------------------------------------- integration files

def require_managed(path: Path) -> None:
    if path.exists() and MARKER not in path.read_text(encoding="utf-8", errors="replace"):
        raise InstallError(f"{path} exists and was not written by this installer; move it away first")


def write_managed(path: Path, body: str) -> None:
    require_managed(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    os.chmod(path, 0o600 if path.suffix == ".service" else 0o644)


def _unit_quote(path: Path) -> str:
    value = str(path)
    if any(character in value for character in '"\\\n%$'):
        raise InstallError(f"unsupported character in path for the systemd unit: {value!r}")
    return f'"{value}"' if " " in value else value


def unit_body(layout: Layout) -> str:
    app = layout.current / "app"
    python = layout.current / "venv" / "bin" / "python"
    return f"""{MARKER}
[Unit]
Description=Virtuoso local orchestration service (user)
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
Type=simple
Environment=VIRTUOSO_AGENT_POLICY_BASELINE=desktop
Environment=VIRTUOSO_DEPLOYMENT_PROFILE=desktop
EnvironmentFile={_unit_quote(layout.env_file)}
WorkingDirectory={_unit_quote(app)}
ExecStart={_unit_quote(python)} {_unit_quote(app / "scripts" / "run_pilot_service.py")}
RuntimeDirectory={RUNTIME_DIRECTORY}
RuntimeDirectoryMode=0700
Restart=on-failure
RestartSec=5
TimeoutStopSec=45
KillSignal=SIGTERM
KillMode=mixed
UMask=0077
NoNewPrivileges=true

[Install]
WantedBy=default.target
"""


def _desktop_quote(value: object) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def desktop_body(layout: Layout, env_values: Mapping[str, str]) -> str:
    python = layout.current / "venv" / "bin" / "python"
    launcher = layout.current / "app" / "bin" / "virtuoso-desktop"
    exec_line = " ".join(_desktop_quote(part) for part in (python, launcher))
    if web_bind(env_values) == "unix":
        target = f"--socket {_desktop_quote(env_values['VIRTUOSO_WEB_SOCKET'])}"
    else:
        target = f"--server http://127.0.0.1:{env_values.get('VIRTUOSO_WEB_PORT', DEFAULT_PORT)}"
    return f"""[Desktop Entry]
{MARKER}
Type=Application
Name=Virtuoso Desktop
Comment=Local, human-governed agent orchestration
Exec={exec_line} {target}
Icon=utilities-terminal
Terminal=false
Categories=Development;
StartupNotify=true
"""


# --------------------------------------------------------------------------- systemd

class Systemd:
    def __init__(self, executable: Optional[str]):
        self.executable = executable

    def call(self, *arguments: str, check: bool = True) -> Optional[subprocess.CompletedProcess]:
        if self.executable is None:
            return None
        return run([self.executable, "--user", *arguments], check=check)

    def is_active(self) -> bool:
        result = self.call("is-active", "--quiet", SERVICE_NAME, check=False)
        return result is not None and result.returncode == 0


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = path

    def connect(self) -> None:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(self.timeout)
        try:
            connection.connect(self.socket_path)
        except OSError:
            connection.close()
            raise
        self.sock = connection


HEALTH_PATH = "/health"


def _probe(env_values: Mapping[str, str]) -> int:
    """HTTP status of the control API's light health route.

    Not the dashboard page ``/``: it reads every project and can outlast the
    per-request timeout on a cold start while the service is healthy (#185).
    """
    if web_bind(env_values) == "unix":
        connection = _UnixHTTPConnection(env_values["VIRTUOSO_WEB_SOCKET"], timeout=3)
        try:
            connection.request("GET", HEALTH_PATH)
            return connection.getresponse().status
        finally:
            connection.close()
    port = env_values.get("VIRTUOSO_WEB_PORT", str(DEFAULT_PORT))
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{HEALTH_PATH}", timeout=3) as response:
        return response.status


def service_address(env_values: Mapping[str, str]) -> str:
    if web_bind(env_values) == "unix":
        return f"unix:{env_values['VIRTUOSO_WEB_SOCKET']}"
    return f"http://127.0.0.1:{env_values.get('VIRTUOSO_WEB_PORT', DEFAULT_PORT)}/"


def wait_healthy(env_values: Mapping[str, str], timeout: float = 30.0) -> None:
    address = service_address(env_values)
    deadline = time.monotonic() + timeout
    last = "no response"
    while time.monotonic() < deadline:
        try:
            status = _probe(env_values)
            if status == 200:
                log(f"service answers at {address}")
                return
            last = f"HTTP {status}"
        except urllib.error.HTTPError as error:
            last = f"HTTP {error.code}"
        except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
            last = str(error)
        time.sleep(1)
    raise InstallError(f"service did not answer at {address} within {timeout:.0f}s ({last}); "
                       f"see: journalctl --user -u {SERVICE_NAME}")


# --------------------------------------------------------------------------- commands

def activate(layout: Layout, release: Path, env_values: Mapping[str, str], systemd: Systemd, *,
             label: str, start: bool, enable: bool) -> None:
    projects_root = Path(env_values["VIRTUOSO_PROJECTS_ROOT"])
    was_active = systemd.is_active()
    if was_active:
        log("stopping the running service for the switch")
        systemd.call("stop", SERVICE_NAME)
    backup = backup_projects(layout, projects_root, label)
    if not projects_root.exists():
        make_private_dir(projects_root)
        log(f"created empty projects root {projects_root}")
    require_managed(layout.unit_file)
    require_managed(layout.desktop_file)
    previous_before = layout.previous.resolve() if layout.previous.is_symlink() else None
    old = switch_current(layout, release)
    try:
        verify_backup(backup, projects_root)
    except InstallError:
        if old is not None:
            point(layout.current, old)
            log(f"current restored to {old.name}")
        if previous_before is not None:
            point(layout.previous, previous_before)
        elif layout.previous.is_symlink():
            layout.previous.unlink()
        raise
    write_managed(layout.unit_file, unit_body(layout))
    write_managed(layout.desktop_file, desktop_body(layout, env_values))
    systemd.call("daemon-reload")
    if enable:
        systemd.call("enable", SERVICE_NAME)
    if start or was_active:
        systemd.call("start", SERVICE_NAME)
        if systemd.executable is not None:
            wait_healthy(env_values)
    log(f"current -> {release.name}" + (f" (previous: {old.name})" if old and old != release else ""))


def command_install(options, layout: Layout, systemd: Systemd) -> None:
    problems = prerequisite_report(options.python)
    if problems:
        raise InstallError("prerequisites missing:\n  " + "\n  ".join(problems))
    for warning in prerequisite_warnings():
        log(f"warning: {warning}")
    os.umask(0o077)
    make_private_dir(layout.prefix)
    env_values = ensure_env_file(
        layout,
        projects_root=None if options.projects_root is None else Path(options.projects_root),
        port=options.port, environ=os.environ, web=options.web,
    )
    if web_bind(env_values) == "tcp" and not options.web:
        log("warning: this install serves the control API on loopback TCP without identity proof; "
            "run 'migrate-to-unix' to switch to the Unix socket (ADR 0034)")
    commit = resolve_commit(Path(options.source), options.ref)
    release = build_release(layout, Path(options.source), commit, python=options.python,
                            offline=options.offline, env_values=env_values)
    activate(layout, release, env_values, systemd, label=release.name,
             start=options.start, enable=options.enable)


def command_rollback(options, layout: Layout, systemd: Systemd) -> None:
    if not layout.previous.is_symlink():
        raise InstallError("no previous release recorded; nothing to roll back to")
    target = layout.previous.resolve()
    if not (target / "RELEASE.json").is_file():
        raise InstallError(f"previous release {target} is incomplete")
    os.umask(0o077)
    env_values = ensure_env_file(layout, projects_root=None, port=None, environ=os.environ)
    verify_release(target, env_values)
    activate(layout, target, env_values, systemd, label=f"rollback-{target.name}",
             start=options.start, enable=False)


def migrated_env_text(text: str, bind_values: Mapping[str, str]) -> str:
    """``text`` with its bind keys replaced by ``bind_values``; every other line kept as is."""
    replaced = set(TCP_BIND_KEYS) | set(UNIX_BIND_KEYS) | {"VIRTUOSO_WEB_BIND"}
    block = [f"{key}={value}" for key, value in bind_values.items()]
    lines: List[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == TCP_COMMENT:
            lines.append(UNIX_COMMENT)
            continue
        key = stripped.split("=", 1)[0].strip() if "=" in stripped and not stripped.startswith("#") else None
        if key in replaced:
            if key == "VIRTUOSO_WEB_BIND" and block:
                lines.extend(block)
                block = []
            continue
        lines.append(line)
    return "\n".join(lines + block) + "\n"


def write_private(path: Path, text: str) -> None:
    """Replace ``path`` atomically with a 0600 file holding ``text``."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        if temporary.exists():
            temporary.unlink()
        raise


def command_migrate_to_unix(options, layout: Layout, systemd: Systemd) -> None:
    """Switch an existing TCP install to the Unix socket; restore the old env on failure."""
    os.umask(0o077)
    if not layout.env_file.exists():
        raise InstallError(f"{layout.env_file} does not exist; run 'install' first")
    values = ensure_env_file(layout, projects_root=None, port=None, environ=os.environ)
    if web_bind(values) == "unix":
        log(f"{layout.env_file} already serves a Unix socket; nothing to migrate")
        return
    if not (layout.current / "RELEASE.json").is_file():
        raise InstallError("no installed release; run 'install' first")
    require_managed(layout.unit_file)
    require_managed(layout.desktop_file)
    bind_values = unix_bind_values(os.environ)
    new_values = {key: value for key, value in values.items()
                  if key not in TCP_BIND_KEYS and key != "VIRTUOSO_WEB_BIND"}
    new_values.update(bind_values)
    # Prove the release accepts the new settings before anything changes.
    verify_release(layout.current.resolve(), new_values)
    original = layout.env_file.read_text(encoding="utf-8")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = layout.config_dir / f"virtuoso.env.tcp-{stamp}"
    descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(original)
    log(f"saved the TCP env file to {backup}")
    was_active = systemd.is_active()
    if was_active:
        log("stopping the running service for the switch")
        systemd.call("stop", SERVICE_NAME)
    write_private(layout.env_file, migrated_env_text(original, bind_values))
    try:
        write_managed(layout.unit_file, unit_body(layout))
        write_managed(layout.desktop_file, desktop_body(layout, new_values))
        systemd.call("daemon-reload")
        if was_active or options.start:
            systemd.call("start", SERVICE_NAME)
            if systemd.executable is not None:
                wait_healthy(new_values)
    except InstallError as error:
        write_private(layout.env_file, original)
        write_managed(layout.desktop_file, desktop_body(layout, values))
        systemd.call("daemon-reload", check=False)
        if was_active:
            systemd.call("restart", SERVICE_NAME, check=False)
        raise InstallError(f"switch to the Unix socket failed and the TCP env file was restored "
                           f"(copy kept at {backup}): {error}") from error
    log(f"control API now served at {service_address(new_values)}; TCP env kept at {backup}")
    if not (was_active or options.start):
        log("the service was not running; start it with --start or "
            f"systemctl --user start {SERVICE_NAME}")


def command_uninstall(options, layout: Layout, systemd: Systemd) -> None:
    if not options.yes:
        raise InstallError("uninstall removes installed releases, the unit and the launcher; "
                           "rerun with --yes (projects, backups and the env file are kept)")
    if systemd.is_active():
        systemd.call("stop", SERVICE_NAME)
    if layout.unit_file.exists():
        systemd.call("disable", SERVICE_NAME, check=False)
    for path in (layout.unit_file, layout.desktop_file):
        if path.exists():
            require_managed(path)
            path.unlink()
    for link in (layout.current, layout.previous):
        if link.is_symlink():
            link.unlink()
    if layout.releases.exists():
        shutil.rmtree(layout.releases)
    systemd.call("daemon-reload")
    kept = [layout.env_file, layout.backups]
    if layout.env_file.exists():
        kept.append(Path(parse_env_file(layout.env_file).get("VIRTUOSO_PROJECTS_ROOT", "")))
    log("removed releases, unit and launcher; kept: " + ", ".join(str(p) for p in kept if str(p)))


def command_check(options, layout: Layout, systemd: Systemd) -> None:
    problems = prerequisite_report(options.python)
    for problem in problems:
        log(f"missing: {problem}")
    for warning in prerequisite_warnings():
        log(f"warning: {warning}")
    log(f"agent PATH would be: {agent_path(os.environ)}")
    if layout.env_file.is_file() and web_bind(parse_env_file(layout.env_file)) == "tcp":
        log("warning: the control API is served on loopback TCP without identity proof; "
            "'migrate-to-unix' switches it to the Unix socket (ADR 0034)")
    if problems:
        raise InstallError("host is not ready")
    log("host is ready")


def parser() -> argparse.ArgumentParser:
    repository = Path(__file__).resolve().parents[1]
    result = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    result.add_argument("command", nargs="?", default="install",
                        choices=("install", "rollback", "uninstall", "check", "migrate-to-unix"))
    result.add_argument("--source", default=str(repository), help="git checkout to release from")
    result.add_argument("--ref", default="HEAD", help="commit, tag or branch to install (default HEAD)")
    result.add_argument("--projects-root", help="existing data root to use in place (first install only)")
    result.add_argument("--web", action="store_true",
                        help="first install only: serve the control API on loopback TCP so a browser "
                             "can use the Web UI (no identity proof; default is the Unix socket)")
    result.add_argument("--port", type=int,
                        help=f"loopback Web port with --web (first install only, default {DEFAULT_PORT})")
    result.add_argument("--python", default=sys.executable, help="interpreter for the release venv")
    result.add_argument("--offline", action="store_true",
                        help="no pip: venv sees system/user site packages (deps must be present)")
    result.add_argument("--no-systemd", action="store_true", help="do not call systemctl")
    result.add_argument("--systemctl", default="systemctl", help=argparse.SUPPRESS)
    result.add_argument("--enable", action="store_true", help="enable the user service at login")
    result.add_argument("--start", action="store_true", help="start the service and wait until it answers")
    result.add_argument("--yes", action="store_true", help="confirm uninstall")
    return result


def main(argv: Optional[Sequence[str]] = None) -> int:
    options = parser().parse_args(argv)
    if os.geteuid() == 0:
        log("refusing to run as root: this is a per-user install")
        return 2
    if options.port is not None and not 1024 <= options.port <= 65535:
        log("--port must be between 1024 and 65535")
        return 2
    layout = Layout.for_user(os.environ)
    systemd = Systemd(None if options.no_systemd else options.systemctl)
    handlers = {"install": command_install, "rollback": command_rollback,
                "uninstall": command_uninstall, "check": command_check,
                "migrate-to-unix": command_migrate_to_unix}
    try:
        handlers[options.command](options, layout, systemd)
    except InstallError as error:
        log(f"stopped: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
