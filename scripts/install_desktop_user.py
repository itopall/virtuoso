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

The service runs ``scripts/run_pilot_service.py`` (supervisor + Web) on
127.0.0.1 in the TCP mode browsers need. That mode has no identity proof: any
local process can call it; the browser guard only stops other web sites.
"""

from __future__ import annotations

import argparse
import ctypes.util
import hashlib
import json
import os
import shlex
import shutil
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


def ensure_env_file(layout: Layout, *, projects_root: Optional[Path], port: Optional[int],
                    environ: Mapping[str, str]) -> Dict[str, str]:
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
    values = {
        "VIRTUOSO_PROJECTS_ROOT": str(root),
        "VIRTUOSO_WEB_BIND": "tcp",
        "VIRTUOSO_WEB_HOST": "127.0.0.1",
        "VIRTUOSO_WEB_PORT": str(port or DEFAULT_PORT),
        "VIRTUOSO_WEB_LEGACY_TCP_PRINCIPAL": "true",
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
         "# Loopback TCP without identity proof (needed by browsers); see RUNNING_DESKTOP.md."]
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
            run([str(staging / "venv" / "bin" / "python"), "-m", "pip", "install",
                 "--disable-pip-version-check", "--no-input",
                 "-r", str(staging / "app" / "requirements.txt"),
                 "-r", str(staging / "app" / "requirements-desktop.txt")])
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


def desktop_body(layout: Layout, port: str) -> str:
    python = layout.current / "venv" / "bin" / "python"
    launcher = layout.current / "app" / "bin" / "virtuoso-desktop"
    exec_line = " ".join(
        '"' + str(part).replace("\\", "\\\\").replace('"', '\\"') + '"'
        for part in (python, launcher)
    )
    return f"""[Desktop Entry]
{MARKER}
Type=Application
Name=Virtuoso Desktop
Comment=Local, human-governed agent orchestration
Exec={exec_line} --server http://127.0.0.1:{port}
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


def wait_healthy(port: str, timeout: float = 30.0) -> None:
    url = f"http://127.0.0.1:{port}/"
    deadline = time.monotonic() + timeout
    last = "no response"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                if response.status == 200:
                    log(f"service answers at {url}")
                    return
                last = f"HTTP {response.status}"
        except (urllib.error.URLError, OSError) as error:
            last = str(error)
        time.sleep(1)
    raise InstallError(f"service did not answer at {url} within {timeout:.0f}s ({last}); "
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
    write_managed(layout.desktop_file, desktop_body(layout, env_values.get("VIRTUOSO_WEB_PORT", str(DEFAULT_PORT))))
    systemd.call("daemon-reload")
    if enable:
        systemd.call("enable", SERVICE_NAME)
    if start or was_active:
        systemd.call("start", SERVICE_NAME)
        if systemd.executable is not None:
            wait_healthy(env_values.get("VIRTUOSO_WEB_PORT", str(DEFAULT_PORT)))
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
        port=options.port, environ=os.environ,
    )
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
    if problems:
        raise InstallError("host is not ready")
    log("host is ready")


def parser() -> argparse.ArgumentParser:
    repository = Path(__file__).resolve().parents[1]
    result = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    result.add_argument("command", nargs="?", default="install",
                        choices=("install", "rollback", "uninstall", "check"))
    result.add_argument("--source", default=str(repository), help="git checkout to release from")
    result.add_argument("--ref", default="HEAD", help="commit, tag or branch to install (default HEAD)")
    result.add_argument("--projects-root", help="existing data root to use in place (first install only)")
    result.add_argument("--port", type=int, help=f"loopback Web port (first install only, default {DEFAULT_PORT})")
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
                "uninstall": command_uninstall, "check": command_check}
    try:
        handlers[options.command](options, layout, systemd)
    except InstallError as error:
        log(f"stopped: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
