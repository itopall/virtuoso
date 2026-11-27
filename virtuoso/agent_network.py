"""The agent box's network: its own network namespace, NAT to the outside
through slirp4netns, no host loopback, no LAN, no IPv6.

Order, for every box with the slirp network (``start_boxed``):

1. bwrap starts with ``--info-fd`` (it reports the box's pid) and
   ``--block-fd``: the command does not start yet.
2. slirp4netns attaches to the box's network namespace, given by path
   together with the user namespace that owns it.
   ``--disable-host-loopback`` closes 10.0.2.2 (the host's 127.0.0.1, where
   a TCP control API or any local service would be); ``--enable-seccomp``
   limits slirp itself, which parses what the box sends.
   (``--enable-sandbox`` is unreliable without root and is not used; an
   open risk recorded in the ADR.)
3. Virtuoso enters that user namespace and the network namespace (nsenter)
   and adds an ``unreachable`` route for every IPv4 range that is not the
   internet; the slirp subnet 10.0.2.0/24 (DNS on 10.0.2.3) stays, being
   more specific. IPv6 is closed: the tap's link-local address is flushed
   and ``::/0`` is unreachable. The routes are read back; only when all are
   there is the command released.
4. When the command ends (or the box fails, or Virtuoso dies), the exit pipe
   slirp4netns holds closes and slirp4netns exits.

Any failure before the command starts kills the box and raises
AgentBoxUnavailable: no command runs with a network that is not this one.

Source: the agent-box branch (368dca2, 3f812c8, b9948a9); the preview port
forwarding (dd8f7a4) is not part of it.
"""

import dataclasses
import fcntl
import json
import os
import select
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import List, Optional, Sequence

from virtuoso.agent_box import NETWORK_SLIRP, AgentBoxUnavailable, BoxSpec, bwrap_argv

# Unreachable from the box: every IPv4 range that is not the internet (IANA
# special-purpose, not globally reachable): this network, private, shared
# (CGNAT), loopback (the box's own lo stays: the local table answers it
# first), link-local (cloud metadata), IETF protocol assignments,
# documentation, benchmarking, multicast and reserved/broadcast.
LAN_RANGES = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.168.0.0/16",
    "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
)
SLIRP_TAP = "tap0"
# slirp4netns's built-in DNS forwarder (it resolves through the host).
SLIRP_DNS = "10.0.2.3"
RESOLV_CONF = Path("/etc/resolv.conf")
STEP_TIMEOUT_SECONDS = 10.0
NS_GET_USERNS = 0xB701


def _read_until(descriptor: int, predicate, timeout: float) -> bytes:
    data = b""
    deadline = time.monotonic() + timeout
    while not predicate(data):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AgentBoxUnavailable("the box did not report in time")
        ready, _, _ = select.select([descriptor], [], [], remaining)
        if not ready:
            continue
        chunk = os.read(descriptor, 4096)
        if not chunk:
            break
        data += chunk
    return data


class SlirpNetwork:
    """slirp4netns for one box, from attach to close."""

    def __init__(self) -> None:
        self.slirp: Optional[subprocess.Popen] = None
        self._exit_write: Optional[int] = None
        self._fds: List[int] = []
        self.box_pid: Optional[int] = None

    def attach(self, info_read: int, block_write: int) -> None:
        """Steps 2 and 3, then release the command (step 1 is the caller's)."""
        info = _read_until(info_read, lambda data: b"}" in data, STEP_TIMEOUT_SECONDS)
        try:
            self.box_pid = int(json.loads(info[: info.index(b"}") + 1])["child-pid"])
        except (ValueError, KeyError, TypeError):
            raise AgentBoxUnavailable("bwrap did not report the box") from None
        try:
            net = os.open(f"/proc/{self.box_pid}/ns/net", os.O_RDONLY | os.O_CLOEXEC)
            self._fds.append(net)
            owner = fcntl.ioctl(net, NS_GET_USERNS)
            self._fds.append(owner)
        except OSError as error:
            raise AgentBoxUnavailable(
                f"the box's network namespace is unreachable: {error.strerror}"
            ) from None
        slirp = shutil.which("slirp4netns")
        nsenter = shutil.which("nsenter")
        ip = shutil.which("ip")
        if not (slirp and nsenter and ip):
            raise AgentBoxUnavailable("slirp4netns, nsenter or ip is not installed")
        ready_read, ready_write = os.pipe()
        exit_read, self._exit_write = os.pipe()
        try:
            self.slirp = subprocess.Popen(
                [
                    slirp, "--configure", "--mtu=65520", "--disable-host-loopback",
                    "--enable-seccomp",
                    "--ready-fd", str(ready_write), "--exit-fd", str(exit_read),
                    "--netns-type=path", f"--userns-path=/proc/self/fd/{owner}",
                    f"/proc/self/fd/{net}", SLIRP_TAP,
                ],
                pass_fds=(ready_write, exit_read, net, owner),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            raise AgentBoxUnavailable(f"slirp4netns did not start: {error.strerror}") from None
        finally:
            os.close(ready_write)
            os.close(exit_read)
        try:
            ready = _read_until(ready_read, lambda data: bool(data), STEP_TIMEOUT_SECONDS)
        finally:
            os.close(ready_read)
        if not ready:
            raise AgentBoxUnavailable("slirp4netns did not configure the box's network")
        self._close_lan(nsenter, ip, net, owner)
        os.write(block_write, b"1")

    def _close_lan(self, nsenter: str, ip: str, net: int, owner: int) -> None:
        def inside(*argv):
            return subprocess.run(
                [nsenter, f"--user=/proc/self/fd/{owner}", f"--net=/proc/self/fd/{net}",
                 "--preserve-credentials", ip, *argv],
                pass_fds=(net, owner), capture_output=True, text=True,
                timeout=STEP_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL, check=False,
            )

        for cidr in LAN_RANGES:
            if inside("route", "add", "unreachable", cidr).returncode != 0:
                raise AgentBoxUnavailable(f"the box's LAN route {cidr} cannot be set")
        shown = inside("-4", "route", "show")
        present = {
            line.split()[1] for line in shown.stdout.splitlines()
            if line.startswith("unreachable ")
        }
        if shown.returncode != 0 or not set(LAN_RANGES) <= present:
            raise AgentBoxUnavailable("the box's LAN routes are not all in place")
        # No IPv6 out of the box: the tap's link-local address goes, and an
        # unreachable default (metric 1) wins over any advertised default.
        for argv in (
            ("-6", "addr", "flush", "dev", SLIRP_TAP, "scope", "link"),
            ("-6", "route", "add", "unreachable", "::/0", "metric", "1"),
        ):
            if inside(*argv).returncode != 0:
                raise AgentBoxUnavailable("the box's IPv6 cannot be closed")
        addresses = inside("-6", "addr", "show", "dev", SLIRP_TAP)
        routes = inside("-6", "route", "show")
        if (
            addresses.returncode != 0 or "inet6" in addresses.stdout
            or routes.returncode != 0
            or not any(line.startswith(("unreachable default", "unreachable ::/0"))
                       for line in routes.stdout.splitlines())
        ):
            raise AgentBoxUnavailable("the box's IPv6 is not closed")

    def close(self) -> None:
        """slirp4netns exits when its exit pipe closes; waited for, killed
        if it does not."""
        if self._exit_write is not None:
            os.close(self._exit_write)
            self._exit_write = None
        if self.slirp is not None and self.slirp.poll() is None:
            try:
                self.slirp.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.slirp.kill()
                self.slirp.wait()
        for descriptor in self._fds:
            try:
                os.close(descriptor)
            except OSError:
                pass
        self._fds = []


def resolv_conf_target(path: Path = RESOLV_CONF) -> Path:
    """Where the box's /etc/resolv.conf leads: /etc/resolv.conf itself, or
    the file its symlink names (systemd-resolved's stub under /run)."""
    if not os.path.islink(path):
        return path
    return Path(os.path.normpath(os.path.join(os.path.dirname(path), os.readlink(path))))


def _with_slirp_dns(spec: BoxSpec) -> "tuple[BoxSpec, str]":
    """``spec`` with a resolver file naming slirp's DNS, and the private
    directory holding it (removed by the caller)."""
    directory = tempfile.mkdtemp(prefix="virtuoso-box-dns-")
    source = Path(directory) / "resolv.conf"
    source.write_text(f"nameserver {SLIRP_DNS}\n", encoding="ascii")
    source.chmod(0o444)
    return dataclasses.replace(spec, resolv_conf=(source, resolv_conf_target())), directory


class BoxedProcess:
    """A process started in a box, with its network when it has one."""

    def __init__(
        self, process: subprocess.Popen, network: Optional[SlirpNetwork],
        dns_directory: Optional[str] = None,
    ) -> None:
        self.process = process
        self.network = network
        self._dns_directory = dns_directory

    def close(self) -> None:
        try:
            if self.network is not None:
                self.network.close()
        finally:
            if self._dns_directory is not None:
                shutil.rmtree(self._dns_directory, ignore_errors=True)
                self._dns_directory = None


def _kill(process: subprocess.Popen, own_group: bool) -> None:
    try:
        if own_group:
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass
    process.wait()
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            stream.close()


def start_boxed(spec: BoxSpec, argv: Sequence[str], **popen_options) -> BoxedProcess:
    """Popen ``argv`` in the box ``spec``; with the slirp network the command
    starts only once the network is attached and the LAN is closed.
    ``popen_options`` go to Popen (pass_fds is the box's own)."""
    if "pass_fds" in popen_options:
        raise ValueError("pass_fds is set by start_boxed")
    # Descriptors of verified directories bound with --ro-bind-fd.
    bound_fds = tuple(entry.fd for entry in spec.mapped_read_only if entry.fd is not None)
    if spec.network != NETWORK_SLIRP:
        return BoxedProcess(
            subprocess.Popen(bwrap_argv(spec, argv), pass_fds=bound_fds, **popen_options), None,
        )
    spec, dns_directory = _with_slirp_dns(spec)
    info_read, info_write = os.pipe()
    block_read, block_write = os.pipe()
    network = SlirpNetwork()
    try:
        process = subprocess.Popen(
            bwrap_argv(spec, argv, info_fd=info_write, block_fd=block_read),
            pass_fds=(info_write, block_read, *bound_fds), **popen_options,
        )
    except BaseException:
        for descriptor in (info_read, info_write, block_read, block_write):
            os.close(descriptor)
        shutil.rmtree(dns_directory, ignore_errors=True)
        raise
    os.close(info_write)
    os.close(block_read)
    try:
        network.attach(info_read, block_write)
    except BaseException:
        _kill(process, bool(popen_options.get("start_new_session")))
        network.close()
        shutil.rmtree(dns_directory, ignore_errors=True)
        raise
    finally:
        os.close(info_read)
        os.close(block_write)
    return BoxedProcess(process, network, dns_directory)


def box_launcher(spec: BoxSpec):
    """A ProcessRunner launcher (virtuoso/process.py) that starts the command
    in the box ``spec`` and closes its network when the command is done."""

    def launch(argv: Sequence[str], **popen_options):
        boxed = start_boxed(spec, argv, **popen_options)
        return boxed.process, boxed.close

    return launch


__all__ = ["LAN_RANGES", "BoxedProcess", "SlirpNetwork", "box_launcher", "start_boxed"]
