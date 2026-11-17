"""agent-box: run an agent, or a command it controls, in a bubblewrap box.

The box is a whitelist. Its root is an empty tmpfs; only the system
directories (read-only), the toolchains the command needs (read-only), the
agent's home and the task workspace are bound into it, each at its host
path. Everything else of the host is absent: the daemon's (or operator's)
home, ``/run/user/<uid>``, the host ``/tmp``, the control socket's
directory, every project but the task's own and Virtuoso's state under
``<projects>/.virtuoso`` except the openings the spec names. Directories
under the system paths that hold Virtuoso's own configuration
(``/etc/virtuoso``) are covered by an empty tmpfs.

The box always has its own network namespace: abstract unix sockets (X11,
dbus) belong to the network namespace, so a box sharing the host's network
would reach them. ``NETWORK_NONE`` leaves it without a network;
``NETWORK_SLIRP`` (PR5) gives it a NAT to the outside through slirp4netns.

The box does not build the command's environment. The agent environment
policy (virtuoso/agents/environment.py) does; ``box_environment`` only sets
``TMPDIR`` (and ``HOME`` when the box has no home of its own).

``bwrap_argv`` is pure: what is mounted comes from the ``BoxSpec`` and from
``host_system_layout()``, which the caller reads once.

Source: the agent-box branch (f5e4180, 2b0398f, 5d52b4b), adapted to
master's service-UID model and agent environment policy.
"""

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence, Tuple

NETWORK_NONE = "none"
NETWORK_SLIRP = "slirp"
NETWORKS = (NETWORK_NONE, NETWORK_SLIRP)

# Settings.agent_box (VIRTUOSO_AGENT_BOX).
AGENT_BOX_REQUIRED = "required"
AGENT_BOX_OFF = "off"
AGENT_BOX_MODES = (AGENT_BOX_REQUIRED, AGENT_BOX_OFF)

SYSTEM_PATHS = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/etc", "/opt")
# Inside the system paths, covered by an empty tmpfs when they exist:
# Virtuoso's own configuration (its EnvironmentFile holds tokens).
HIDDEN_PATHS = ("/etc/virtuoso",)
# $HOME of a box without a home of its own: inside the box's /tmp tmpfs.
EPHEMERAL_HOME = "/tmp/home"

READ_ONLY = "ro"
WRITABLE = "rw"


class BoxSpecError(ValueError):
    """The spec would bind something the box must never see."""


class AgentBoxUnavailable(RuntimeError):
    """The agent box is required and cannot be built; the agent must not run."""


@dataclass(frozen=True)
class SystemEntry:
    """A system path as the host has it: a directory bound read-only, or a
    symlink recreated in the box (``/lib -> usr/lib``)."""

    path: str
    symlink_target: Optional[str] = None


@dataclass(frozen=True)
class BoxSpec:
    # The agent's home, bound writable; None gives the box EPHEMERAL_HOME.
    home: Optional[Path] = None
    writable: Tuple[Path, ...] = ()
    read_only: Tuple[Path, ...] = ()
    workdir: Optional[Path] = None
    network: str = NETWORK_NONE
    new_session: bool = True
    # Paths no bind may contain (a bind may sit below one, never at or above
    # it). The host home, /run/user/<uid>, /tmp and / always are.
    protected: Tuple[Path, ...] = ()
    # Directories no bind may contain either, and inside which a bind must
    # lie within one of ``openings`` (the projects root: opened only at the
    # task's workspace and the run's home).
    sealed: Tuple[Path, ...] = ()
    openings: Tuple[Path, ...] = ()
    # Covered by an empty tmpfs in the box when they exist on the host.
    hidden: Tuple[str, ...] = HIDDEN_PATHS
    host_home: Path = field(default_factory=Path.home)
    system: Tuple[SystemEntry, ...] = ()
    bwrap: str = "bwrap"
    # (host file, path in the box): the box's resolver configuration, bound
    # read-only where the box's /etc/resolv.conf leads (the slirp network's
    # DNS; virtuoso/agent_network.py writes it).
    resolv_conf: Optional[Tuple[Path, Path]] = None


def host_system_layout(paths: Sequence[str] = SYSTEM_PATHS) -> Tuple[SystemEntry, ...]:
    entries = []
    for path in paths:
        if os.path.islink(path):
            entries.append(SystemEntry(path, os.readlink(path)))
        elif os.path.isdir(path):
            entries.append(SystemEntry(path))
    return tuple(entries)


def _absolute(path) -> Path:
    path = Path(path)
    if not path.is_absolute():
        raise BoxSpecError(f"box paths must be absolute: {path}")
    return Path(os.path.normpath(path))


def _within(path: Path, directory: Path) -> bool:
    return path == directory or directory in path.parents


def _always_protected(spec: BoxSpec) -> Tuple[Path, ...]:
    return (
        Path("/"), Path("/tmp"), Path("/run/user") / str(os.getuid()),
        Path(spec.host_home), *map(Path, spec.protected),
    )


def _mounts(spec: BoxSpec) -> list:
    """(kind, path) for every bind, parents before children, so a read-only
    directory inside a writable one (or the reverse) takes effect."""
    mounts = {}
    writable = (*(() if spec.home is None else (spec.home,)), *spec.writable)
    for kind, paths in ((READ_ONLY, spec.read_only), (WRITABLE, writable)):
        for path in paths:
            path = _absolute(path)
            if path in mounts and mounts[path] != kind:
                raise BoxSpecError(f"bound both read-only and writable: {path}")
            mounts[path] = kind
    protected = [_absolute(path) for path in (*_always_protected(spec), *spec.sealed)]
    sealed = [_absolute(path) for path in spec.sealed]
    openings = [_absolute(path) for path in spec.openings]
    for path in mounts:
        for guarded in protected:
            if _within(guarded, path):
                raise BoxSpecError(f"{path} would expose {guarded} to the box")
        for directory in sealed:
            if _within(path, directory) and not any(
                _within(path, opening) and _within(opening, directory) and opening != directory
                for opening in openings
            ):
                raise BoxSpecError(f"{path} is inside {directory} but in none of its openings")
    return sorted(((kind, path) for path, kind in mounts.items()),
                  key=lambda item: (len(item[1].parts), str(item[1])))


def bwrap_argv(
    spec: BoxSpec,
    argv: Sequence[str],
    *,
    bwrap: Optional[str] = None,
    info_fd: Optional[int] = None,
    block_fd: Optional[int] = None,
) -> list:
    """The bwrap command line that runs ``argv`` in the box ``spec``.
    ``info_fd`` gets bwrap's report (the box's pid); with ``block_fd`` the
    command waits until a byte is written to it (virtuoso/agent_network.py
    attaches the network first)."""
    if spec.network not in NETWORKS:
        raise BoxSpecError(f"unknown box network: {spec.network!r}")
    if not argv:
        raise BoxSpecError("nothing to run in the box")
    command = [
        bwrap or spec.bwrap,
        "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try",
        # Never the host's network namespace (abstract X11/dbus sockets).
        "--unshare-net",
        "--die-with-parent",
    ]
    if spec.new_session:
        command.append("--new-session")
    if info_fd is not None:
        command += ["--info-fd", str(info_fd)]
    if block_fd is not None:
        command += ["--block-fd", str(block_fd)]
    system_paths = []
    for entry in spec.system:
        path = str(_absolute(entry.path))
        system_paths.append(Path(path))
        if entry.symlink_target is not None:
            command += ["--symlink", entry.symlink_target, path]
        else:
            command += ["--ro-bind", path, path]
    for hidden in spec.hidden:
        path = _absolute(hidden)
        if any(_within(path, system) for system in system_paths) and os.path.isdir(path):
            command += ["--tmpfs", str(path)]
    command += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    if spec.resolv_conf is not None:
        source, target = (_absolute(item) for item in spec.resolv_conf)
        if not any(_within(target, system) for system in system_paths):
            command += ["--dir", str(target.parent)]
        command += ["--ro-bind", str(source), str(target)]
    if spec.home is None:
        command += ["--dir", EPHEMERAL_HOME]
    for kind, path in _mounts(spec):
        command += ["--ro-bind" if kind == READ_ONLY else "--bind", str(path), str(path)]
    home = EPHEMERAL_HOME if spec.home is None else str(_absolute(spec.home))
    workdir = str(_absolute(spec.workdir)) if spec.workdir else home
    command += ["--chdir", workdir, "--", *argv]
    return command


def box_environment(spec: BoxSpec, environment: Mapping[str, str]) -> dict:
    """The boxed command's environment: ``environment`` (built by the agent
    environment policy) as it is, with TMPDIR set to the box's own /tmp and,
    for a box without a home, HOME set to EPHEMERAL_HOME."""
    result = dict(environment)
    result["TMPDIR"] = "/tmp"
    if spec.home is None:
        result["HOME"] = EPHEMERAL_HOME
    return result


@dataclass(frozen=True)
class BoxAvailability:
    available: bool
    reason: str = ""


def box_available(network: str = NETWORK_NONE, *, bwrap: str = "bwrap") -> BoxAvailability:
    """Whether a box with ``network`` can be built on this host: bwrap
    starts its namespaces, and slirp4netns is installed when needed."""
    if network not in NETWORKS:
        return BoxAvailability(False, f"unknown box network: {network!r}")
    executable = shutil.which(bwrap)
    if executable is None:
        return BoxAvailability(False, "bwrap is not installed")
    try:
        probe = subprocess.run(
            [executable, "--unshare-pid", "--unshare-ipc", "--unshare-net",
             "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev", "--", "true"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return BoxAvailability(False, f"bwrap did not start: {error}")
    if probe.returncode != 0:
        detail = probe.stderr.decode("utf-8", "replace").strip().splitlines()[:1]
        return BoxAvailability(False, "bwrap cannot build a box: " + (detail[0] if detail else f"exit {probe.returncode}"))
    if network == NETWORK_SLIRP:
        for tool in ("slirp4netns", "nsenter", "ip"):
            if shutil.which(tool) is None:
                return BoxAvailability(False, f"{tool} is not installed")
    return BoxAvailability(True)


# Toolchains under the host home an agent CLI may need, bound read-only when
# they exist: executables and libraries, not configuration. ~/.nvm is not
# one of them: only the node version an executable resolves into is bound.
HOME_TOOLCHAINS = (".local/bin", ".local/lib")
NVM_NODE_VERSIONS = Path(".nvm") / "versions" / "node"


def _nvm_version_dir(resolved: Path, host_home: Path) -> Optional[Path]:
    versions = Path(host_home) / NVM_NODE_VERSIONS
    if versions not in resolved.parents:
        return None
    return versions / resolved.relative_to(versions).parts[0]


def toolchain_paths(
    executable: Optional[str], host_home: Path, *, node: Optional[str] = None,
) -> Tuple[Path, ...]:
    """The home toolchains that exist; for the agent executable and ``node``
    (as found on PATH, resolved): the nvm node version directory they lie
    in, or the resolved file itself when it lies elsewhere under the home."""
    host_home = Path(host_home)
    paths = [host_home / item for item in HOME_TOOLCHAINS if (host_home / item).exists()]
    for candidate in (executable, node):
        if not candidate:
            continue
        resolved = Path(os.path.realpath(candidate))
        if host_home not in resolved.parents:
            continue
        path = _nvm_version_dir(resolved, host_home) or resolved
        if not any(_within(path, existing) for existing in paths):
            paths.append(path)
    return tuple(paths)


def git_metadata_binds(workspace: Path) -> Tuple[Path, ...]:
    """Read-only binds for the Git metadata inside a writable workspace: a
    ``.git`` directory (a project run in shared mode) is bound read-only over
    it, so the agent changes files, never what Virtuoso's own git reads. A
    ``.git`` that is a symlink or not a plain directory or file is refused.
    A ``.git`` file (a task worktree's link) needs nothing here."""
    entry = Path(workspace) / ".git"
    if entry.is_symlink():
        raise AgentBoxUnavailable(f"{entry} is a symlink; it is not bound into a box")
    if entry.is_dir():
        return (entry,)
    if entry.exists() and not entry.is_file():
        raise AgentBoxUnavailable(f"{entry} is not a directory or a file")
    return ()


@dataclass(frozen=True)
class AgentBoxPolicy:
    """Settings.agent_box turned into a box per agent run.

    ``box_for`` returns the BoxSpec to run in, None when the operator turned
    the box off, or raises AgentBoxUnavailable when it is required and
    cannot be built (the agent must then not start)."""

    mode: str = AGENT_BOX_OFF
    projects_root: Optional[Path] = None
    control_socket: Optional[Path] = None
    host_home: Path = field(default_factory=Path.home)
    network: str = NETWORK_SLIRP
    probe: Callable[[str], BoxAvailability] = box_available

    def __post_init__(self) -> None:
        if self.mode not in AGENT_BOX_MODES:
            raise ValueError(f"agent box must be 'required' or 'off', got {self.mode!r}")
        if self.network not in NETWORKS:
            raise ValueError(f"unknown box network: {self.network!r}")

    @classmethod
    def from_settings(cls, settings) -> "AgentBoxPolicy":
        return cls(
            settings.agent_box,
            projects_root=Path(settings.projects_root),
            control_socket=Path(settings.web_socket_path),
        )

    @property
    def required(self) -> bool:
        return self.mode == AGENT_BOX_REQUIRED

    def box_for(
        self,
        executable: Optional[str],
        workspace: Path,
        *,
        read_only: bool,
        home: Optional[Path] = None,
    ) -> Optional[BoxSpec]:
        if not self.required:
            return None
        availability = self.probe(self.network)
        if not availability.available:
            raise AgentBoxUnavailable(availability.reason)
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            raise AgentBoxUnavailable("bwrap is not installed")
        workspace = Path(os.path.realpath(workspace))
        workspace_binds = (workspace,) + git_metadata_binds(workspace)
        protected = ()
        if self.control_socket is not None:
            protected = (Path(self.control_socket).parent,)
        sealed = (Path(os.path.realpath(self.projects_root)),) if self.projects_root else ()
        openings = (workspace, *(() if home is None else (Path(os.path.realpath(home)),)))
        try:
            spec = BoxSpec(
                home=None if home is None else Path(os.path.realpath(home)),
                writable=() if read_only else (workspace,),
                read_only=(workspace_binds if read_only else workspace_binds[1:])
                + toolchain_paths(
                    shutil.which(executable) if executable else None, self.host_home,
                    node=shutil.which("node"),
                ),
                workdir=workspace,
                network=self.network,
                protected=protected,
                sealed=sealed,
                openings=openings,
                host_home=self.host_home,
                system=host_system_layout(),
                bwrap=bwrap,
            )
            # Checks the binds now, so a spec that would expose a protected
            # path is refused before anything starts.
            bwrap_argv(spec, ["true"])
        except BoxSpecError as error:
            raise AgentBoxUnavailable(str(error)) from error
        return spec


def unboxed() -> AgentBoxPolicy:
    """Agents run without a box (the operator's explicit ``off``)."""
    return AgentBoxPolicy(AGENT_BOX_OFF)


__all__ = [
    "AGENT_BOX_MODES", "AGENT_BOX_OFF", "AGENT_BOX_REQUIRED", "AgentBoxPolicy",
    "AgentBoxUnavailable", "BoxAvailability", "BoxSpec", "BoxSpecError",
    "EPHEMERAL_HOME", "NETWORK_NONE", "NETWORK_SLIRP", "SystemEntry",
    "box_available", "box_environment", "bwrap_argv", "git_metadata_binds",
    "host_system_layout", "toolchain_paths", "unboxed",
]
