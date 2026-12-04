"""agent-box: run an agent, or a command it controls, in a bubblewrap box.

The box is a whitelist. Its root is an empty tmpfs; only the system
directories (read-only), the toolchains the command needs (read-only), the
agent's home and the task workspace are bound into it, each at its host
path. Everything else of the host is absent: the daemon's (or operator's)
home, ``/run/user/<uid>``, the host ``/tmp``, the control socket's
directory, every project but the task's own and Virtuoso's state under
``<projects>/.virtuoso`` except the openings the spec names. Directories
under the system paths that hold Virtuoso's own configuration
(``/etc/virtuoso``) or Claude Code's managed settings (``/etc/claude-code``)
are covered by an empty tmpfs.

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

# Settings.codex_boxed_network (VIRTUOSO_CODEX_BOXED_NETWORK).
CODEX_BOXED_NETWORK_OFF = "off"
CODEX_BOXED_NETWORK_ON = "on"
CODEX_BOXED_NETWORK_MODES = (CODEX_BOXED_NETWORK_OFF, CODEX_BOXED_NETWORK_ON)

SYSTEM_PATHS = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/etc", "/opt")
# Inside the system paths, covered by an empty tmpfs when they exist:
# Virtuoso's own configuration (its EnvironmentFile holds tokens), and Claude
# Code's managed settings: they override the run home's empty settings, and
# the host hooks they name fail closed in the box (its root is not root-owned
# there), so the boxed agent could neither write nor run anything (#173).
HIDDEN_PATHS = ("/etc/virtuoso", "/etc/claude-code")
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
class MappedBind:
    """``source`` bound read-only at ``target`` (a different place). With
    ``fd`` (an open descriptor of the checked source directory) bwrap binds
    that descriptor (``--ro-bind-fd``), so a path swapped after the check is
    never what the box sees; ``source`` is then only checked, not opened."""

    source: Path
    target: Path
    fd: Optional[int] = None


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
    # Directories made inside the box's own /tmp (a private Git object
    # directory); nothing of them reaches the host.
    box_dirs: Tuple[str, ...] = ()
    # Variables bwrap sets inside the box (--setenv) after the caller's
    # environment: the box's own Git object directory.
    box_environment: Tuple[Tuple[str, str], ...] = ()
    # Read-only binds at a different place: skill directories of a verified
    # bundle (virtuoso/skill_bundle.py) at the CLI's skill path. The target
    # must lie strictly inside ``home``; the source passes the same
    # protected/sealed checks as every other bind and must not be a link.
    mapped_read_only: Tuple[MappedBind, ...] = ()
    # Empty read-only tmpfs mounts (``--tmpfs`` then ``--remount-ro`` after
    # the mapped binds inside them): the CLI skill roots in the home, which
    # then hold only the mapped skills, and the workspace's own skill
    # directories, which are hidden. Each lies strictly inside ``home`` or a
    # writable bind.
    readonly_tmpfs: Tuple[Path, ...] = ()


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


def _mapped_mounts(spec: BoxSpec) -> list:
    """Every mapped read-only bind, checked: the source like any other bind,
    the target strictly inside the box's own home and not over another
    mapped target; sorted parents first."""
    if not spec.mapped_read_only:
        return []
    if spec.home is None:
        raise BoxSpecError("mapped read-only binds need a home of the box's own")
    home = _absolute(spec.home)
    protected = [_absolute(path) for path in (*_always_protected(spec), *spec.sealed)]
    sealed = [_absolute(path) for path in spec.sealed]
    openings = [_absolute(path) for path in spec.openings]
    result, targets = [], set()
    for entry in spec.mapped_read_only:
        if not isinstance(entry, MappedBind):
            raise BoxSpecError("mapped binds must be MappedBind entries")
        source, target = _absolute(entry.source), _absolute(entry.target)
        if entry.fd is not None and (isinstance(entry.fd, bool) or not isinstance(entry.fd, int) or entry.fd < 0):
            raise BoxSpecError(f"invalid descriptor for {target}")
        if target == home or home not in target.parents:
            raise BoxSpecError(f"mapped bind target {target} is not inside the box home")
        if target in targets:
            raise BoxSpecError(f"mapped bind target bound twice: {target}")
        targets.add(target)
        for guarded in protected:
            if _within(guarded, source):
                raise BoxSpecError(f"{source} would expose {guarded} to the box")
        for directory in sealed:
            if _within(source, directory) and not any(
                _within(source, opening) and _within(opening, directory) and opening != directory
                for opening in openings
            ):
                raise BoxSpecError(f"{source} is inside {directory} but in none of its openings")
        result.append(MappedBind(source, target, entry.fd))
    return sorted(result, key=lambda item: (len(item.target.parts), str(item.target)))


def _readonly_tmpfs(spec: BoxSpec) -> list:
    """The read-only tmpfs paths, each strictly inside the home or a
    writable bind and never at or above a protected path."""
    if not spec.readonly_tmpfs:
        return []
    containers = [
        _absolute(path)
        for path in (*(() if spec.home is None else (spec.home,)), *spec.writable, *spec.read_only)
    ]
    protected = [_absolute(path) for path in _always_protected(spec)]
    result = []
    for path in spec.readonly_tmpfs:
        path = _absolute(path)
        if not any(container in path.parents for container in containers):
            raise BoxSpecError(f"read-only tmpfs {path} is not inside the home or a bind")
        if any(_within(guarded, path) for guarded in protected):
            raise BoxSpecError(f"read-only tmpfs {path} would cover {path}")
        if path in result:
            raise BoxSpecError(f"read-only tmpfs given twice: {path}")
        result.append(path)
    return sorted(result, key=lambda item: (len(item.parts), str(item)))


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
    for directory in ((EPHEMERAL_HOME,) if spec.home is None else ()) + tuple(spec.box_dirs):
        if Path("/tmp") not in _absolute(directory).parents:
            raise BoxSpecError(f"box directories live in the box's /tmp: {directory}")
        command += ["--dir", str(_absolute(directory))]
    for name, value in spec.box_environment:
        command += ["--setenv", name, value]
    for kind, path in _mounts(spec):
        command += ["--ro-bind" if kind == READ_ONLY else "--bind", str(path), str(path)]
    tmpfs = _readonly_tmpfs(spec)
    for path in tmpfs:
        command += ["--tmpfs", str(path)]
    for bind in _mapped_mounts(spec):
        if bind.fd is not None:
            command += ["--ro-bind-fd", str(bind.fd), str(bind.target)]
        else:
            command += ["--ro-bind", str(bind.source), str(bind.target)]
    for path in tmpfs:
        command += ["--remount-ro", str(path)]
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
    codex_boxed_network: bool = False

    def __post_init__(self) -> None:
        if self.mode not in AGENT_BOX_MODES:
            raise ValueError(f"agent box must be 'required' or 'off', got {self.mode!r}")
        if self.network not in NETWORKS:
            raise ValueError(f"unknown box network: {self.network!r}")
        if not isinstance(self.codex_boxed_network, bool):
            raise ValueError("codex_boxed_network must be a boolean")

    @classmethod
    def from_settings(cls, settings) -> "AgentBoxPolicy":
        return cls(
            settings.agent_box,
            projects_root=Path(settings.projects_root),
            control_socket=Path(settings.web_socket_path),
            codex_boxed_network=(
                getattr(settings, "codex_boxed_network", CODEX_BOXED_NETWORK_OFF)
                == CODEX_BOXED_NETWORK_ON
            ),
        )

    @property
    def required(self) -> bool:
        return self.mode == AGENT_BOX_REQUIRED

    def box_for(
        self,
        executable: Optional[str],
        workspace: Optional[Path],
        *,
        read_only: bool,
        home: Optional[Path] = None,
        extra_read_only: Sequence[Path] = (),
        git_writable: bool = False,
        mapped_read_only: Sequence[MappedBind] = (),
        readonly_tmpfs: Sequence[Path] = (),
    ) -> Optional[BoxSpec]:
        """``workspace`` is bound (writable unless ``read_only``) and is the
        working directory; without one (an advisory CLI that gets all its
        input in its prompt) only the home is there. In a linked task
        worktree git works in the box (``worktree_git_binds``); only
        ``git_writable`` (an agent run) may write the worktree's index."""
        if not self.required:
            return None
        availability = self.probe(self.network)
        if not availability.available:
            raise AgentBoxUnavailable(availability.reason)
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            raise AgentBoxUnavailable("bwrap is not installed")
        git = GitBinds()
        if workspace is None:
            workspace_binds: Tuple[Path, ...] = ()
        else:
            workspace = Path(os.path.realpath(workspace))
            workspace_binds = (workspace,) + git_metadata_binds(workspace)
            dotgit = workspace / ".git"
            if dotgit.is_file() and not dotgit.is_symlink() and self.projects_root is not None:
                git = worktree_git_binds(
                    workspace, Path(self.projects_root), writable=git_writable and not read_only,
                )
        protected = ()
        if self.control_socket is not None:
            protected = (Path(self.control_socket).parent,)
        sealed = (Path(os.path.realpath(self.projects_root)),) if self.projects_root else ()
        extra = tuple(Path(os.path.realpath(path)) for path in extra_read_only)
        # A mapped source that is a link (or lies below one) is refused, not
        # resolved: the check and the bind must name the same directory.
        # Targets in the home and tmpfs paths are rebased onto the home's
        # resolved path, as the home itself is.
        resolved_home = None if home is None else Path(os.path.realpath(home))

        def rebase(path: Path) -> Path:
            path = Path(path)
            if home is not None and resolved_home is not None and Path(home) in path.parents:
                return resolved_home / path.relative_to(home)
            return path

        mapped = []
        for entry in mapped_read_only:
            source = Path(os.path.normpath(entry.source))
            if Path(os.path.realpath(source)) != source:
                raise AgentBoxUnavailable(f"mapped bind source is or lies below a link: {source.name}")
            mapped.append(MappedBind(source, rebase(entry.target), entry.fd))
        tmpfs = []
        for path in readonly_tmpfs:
            path = rebase(Path(path))
            if os.path.lexists(path) and (os.path.islink(path) or not os.path.isdir(path)):
                raise AgentBoxUnavailable(f"{path.name} to be hidden is a link or not a directory")
            if Path(os.path.realpath(path.parent)) != path.parent:
                raise AgentBoxUnavailable(f"{path.name} to be hidden lies below a link")
            tmpfs.append(path)
        openings = (
            *workspace_binds[:1], *(() if home is None else (Path(os.path.realpath(home)),)),
            *git.read_only, *git.writable, *extra, *(entry.source for entry in mapped),
        )
        try:
            spec = BoxSpec(
                home=None if home is None else Path(os.path.realpath(home)),
                writable=(() if read_only or workspace is None else (workspace,)) + git.writable,
                read_only=(workspace_binds if read_only else workspace_binds[1:])
                + git.read_only + extra
                + toolchain_paths(
                    shutil.which(executable) if executable else None, self.host_home,
                    node=shutil.which("node"),
                ),
                workdir=workspace,
                box_dirs=git.box_dirs,
                box_environment=git.environment,
                mapped_read_only=tuple(mapped),
                readonly_tmpfs=tuple(tmpfs),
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


# The agent's own Git objects (``git add`` in the box) go here, inside the
# box; the common objects stay read-only as an alternate. Virtuoso never
# reads them: its snapshot hashes every file it commits again from the
# worktree (GitWorktreeManager.snapshot_workspace, ``add --renormalize``).
BOX_GIT_OBJECTS = "/tmp/git-objects"
# Admin directory files bound read-only over a writable admin directory: git
# would follow commondir/gitdir to another repository, and HEAD moves the
# branch the snapshot checks.
ADMIN_READ_ONLY = ("HEAD", "commondir", "gitdir", "config.worktree")


@dataclass(frozen=True)
class GitBinds:
    read_only: Tuple[Path, ...] = ()
    writable: Tuple[Path, ...] = ()
    environment: Tuple[Tuple[str, str], ...] = ()
    box_dirs: Tuple[str, ...] = ()


def _read_line(path: Path) -> Optional[str]:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return path.read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeError):
        return None


def linked_worktree_git(workspace: Path, projects_root: Path) -> Tuple[Path, Path]:
    """(common directory, admin directory) of a linked task worktree,
    checked both ways: the admin directory lies in ``<common>/worktrees/``,
    the common directory is a project's own ``.git`` directly under the
    projects root, and the admin directory's ``gitdir`` points back at this
    worktree's ``.git`` (the worktree's ``.git`` file is the agent's to
    rewrite, so it alone is never trusted)."""
    workspace = Path(os.path.realpath(workspace))
    root = Path(os.path.realpath(projects_root))
    pointer = _read_line(workspace / ".git")
    if pointer is None or not pointer.startswith("gitdir:"):
        raise AgentBoxUnavailable(f"{workspace} has no readable Git link")
    admin = Path(pointer[len("gitdir:"):].strip())
    admin = Path(os.path.normpath(admin if admin.is_absolute() else workspace / admin))
    common = admin.parent.parent
    if (
        admin.is_symlink() or not admin.is_dir()
        or admin.parent.name != "worktrees" or common.name != ".git"
        or common.is_symlink() or not common.is_dir()
        or common.parent.parent != root or common.parent.is_symlink()
    ):
        raise AgentBoxUnavailable(f"{workspace} is not a worktree of a project under the projects root")
    commondir = _read_line(admin / "commondir")
    back = _read_line(admin / "gitdir")
    if commondir is None or Path(os.path.normpath(admin / commondir)) != common:
        raise AgentBoxUnavailable(f"{workspace} Git link is not trusted: commondir")
    if back is None or Path(os.path.normpath(back)) != workspace / ".git":
        raise AgentBoxUnavailable(f"{workspace} Git link is not trusted: gitdir")
    return common, admin


def worktree_git_binds(workspace: Path, projects_root: Path, *, writable: bool) -> GitBinds:
    """What git in the box needs for a linked task worktree: the common
    directory read-only, the admin directory writable only when the agent
    may stage (``writable``; HEAD, commondir, gitdir and config.worktree
    pinned read-only over it), and a private object directory in the box."""
    common, admin = linked_worktree_git(workspace, projects_root)
    pinned = tuple(admin / name for name in ADMIN_READ_ONLY if (admin / name).exists())
    return GitBinds(
        read_only=(common, *pinned) + (() if writable else (admin,)),
        writable=(admin,) if writable else (),
        environment=(
            ("GIT_OBJECT_DIRECTORY", BOX_GIT_OBJECTS),
            ("GIT_ALTERNATE_OBJECT_DIRECTORIES", str(common / "objects")),
        ),
        box_dirs=(BOX_GIT_OBJECTS,),
    )


def unboxed() -> AgentBoxPolicy:
    """Agents run without a box (the operator's explicit ``off``)."""
    return AgentBoxPolicy(AGENT_BOX_OFF)


__all__ = [
    "AGENT_BOX_MODES", "AGENT_BOX_OFF", "AGENT_BOX_REQUIRED", "AgentBoxPolicy",
    "AgentBoxUnavailable", "BoxAvailability", "BoxSpec", "BoxSpecError", "MappedBind",
    "EPHEMERAL_HOME", "NETWORK_NONE", "NETWORK_SLIRP", "SystemEntry",
    "box_available", "box_environment", "bwrap_argv", "git_metadata_binds",
    "host_system_layout", "toolchain_paths", "unboxed",
]
