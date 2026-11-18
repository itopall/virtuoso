"""The agent box's network: slirp4netns NAT, no host loopback, no LAN, no
IPv6, DNS from slirp; the command starts only once all of it is in place
(virtuoso/agent_network.py)."""

import os
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from env_guards import require_slirp

from virtuoso import agent_box, agent_network
from virtuoso.agent_box import (
    NETWORK_NONE,
    NETWORK_SLIRP,
    AgentBoxUnavailable,
    BoxSpec,
    SystemEntry,
    box_available,
    bwrap_argv,
    host_system_layout,
)
from virtuoso.agent_network import LAN_RANGES, SLIRP_DNS, resolv_conf_target, start_boxed


class ResolverBindTests(unittest.TestCase):
    def test_target_follows_a_symlinked_resolv_conf(self):
        with tempfile.TemporaryDirectory() as tmp:
            etc = Path(tmp) / "etc"
            etc.mkdir()
            (etc / "resolv.conf").symlink_to("../run/systemd/resolve/stub-resolv.conf")
            self.assertEqual(resolv_conf_target(etc / "resolv.conf"),
                             Path(tmp) / "run/systemd/resolve/stub-resolv.conf")
            plain = Path(tmp) / "plain.conf"
            plain.write_text("x")
            self.assertEqual(resolv_conf_target(plain), plain)

    def test_resolver_outside_the_system_paths_gets_its_directory(self):
        spec = BoxSpec(system=(SystemEntry("/etc"),),
                       resolv_conf=(Path("/tmp/x/resolv.conf"), Path("/run/systemd/resolve/stub-resolv.conf")))
        argv = bwrap_argv(spec, ["x"])
        directory = argv.index("/run/systemd/resolve")
        self.assertEqual(argv[directory - 1], "--dir")
        bind = argv.index("/run/systemd/resolve/stub-resolv.conf")
        self.assertEqual(argv[bind - 2:bind], ["--ro-bind", "/tmp/x/resolv.conf"])
        self.assertLess(directory, bind)
        self.assertGreater(bind, argv.index("/etc"), "the resolver must cover the bound /etc")

    def test_resolver_inside_etc_needs_no_directory(self):
        spec = BoxSpec(system=(SystemEntry("/etc"),),
                       resolv_conf=(Path("/tmp/x/resolv.conf"), Path("/etc/resolv.conf")))
        argv = bwrap_argv(spec, ["x"])
        bind = argv.index("/etc/resolv.conf")
        self.assertEqual(argv[bind - 2:bind], ["--ro-bind", "/tmp/x/resolv.conf"])
        self.assertNotIn("/etc", [argv[i + 1] for i, item in enumerate(argv) if item == "--dir"])


class StartBoxedTests(unittest.TestCase):
    def test_no_network_box_starts_directly(self):
        with mock.patch.object(agent_network.subprocess, "Popen") as popen:
            start_boxed(BoxSpec(network=NETWORK_NONE), ["true"])
        argv = popen.call_args.args[0]
        self.assertNotIn("--info-fd", argv)
        self.assertNotIn("--block-fd", argv)

    def test_a_network_that_cannot_attach_kills_the_box_before_the_command(self):
        created = []
        real_mkdtemp = tempfile.mkdtemp

        def tracking_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            created.append(path)
            return path

        spawned = []
        real_popen = subprocess.Popen

        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            spawned.append(process)
            return process

        with mock.patch.object(agent_network, "bwrap_argv", return_value=["/bin/sleep", "30"]), \
                mock.patch.object(agent_network.tempfile, "mkdtemp", side_effect=tracking_mkdtemp), \
                mock.patch.object(agent_network.SlirpNetwork, "attach",
                                  side_effect=AgentBoxUnavailable("routes missing")), \
                mock.patch.object(agent_network.subprocess, "Popen", side_effect=spawn):
            with self.assertRaises(AgentBoxUnavailable):
                start_boxed(BoxSpec(network=NETWORK_SLIRP), ["x"], start_new_session=True)
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll(), "the box was left running")
        self.assertTrue(created)
        self.assertFalse(any(os.path.exists(path) for path in created), "DNS directory left behind")

    def test_the_box_waits_for_the_network(self):
        argv = bwrap_argv(BoxSpec(network=NETWORK_SLIRP), ["x"], info_fd=7, block_fd=9)
        self.assertEqual(argv[argv.index("--info-fd") + 1], "7")
        self.assertEqual(argv[argv.index("--block-fd") + 1], "9")
        self.assertLess(argv.index("--block-fd"), argv.index("--"))

    def test_caller_cannot_pass_its_own_descriptors(self):
        with self.assertRaises(ValueError):
            start_boxed(BoxSpec(network=NETWORK_SLIRP), ["x"], pass_fds=(5,))

    def test_slirp_network_needs_its_tools(self):
        ok = subprocess.CompletedProcess([], 0, b"", b"")
        tools = {"bwrap": "/usr/bin/bwrap", "slirp4netns": "/usr/bin/slirp4netns", "nsenter": None}
        with mock.patch.object(agent_box.shutil, "which", side_effect=tools.get), \
                mock.patch.object(agent_box.subprocess, "run", return_value=ok):
            self.assertEqual(box_available(NETWORK_SLIRP).reason, "nsenter is not installed")


class SlirpNetworkUnitTests(unittest.TestCase):
    def test_read_until_timeout(self):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        with self.assertRaises(AgentBoxUnavailable) as ctx:
            agent_network._read_until(r, lambda data: False, timeout=0.01)
        self.assertIn("the box did not report in time", str(ctx.exception))

    def test_read_until_eof_and_empty_select(self):
        r, w = os.pipe()
        os.close(w)
        self.addCleanup(os.close, r)
        calls = [([], [], []), ([r], [], [])]

        def fake_select(*args):
            return calls.pop(0) if calls else ([r], [], [])

        with mock.patch.object(agent_network.select, "select", side_effect=fake_select):
            data = agent_network._read_until(r, lambda data: False, timeout=1.0)
        self.assertEqual(data, b"")

    def test_attach_invalid_json_info(self):
        r_info, w_info = os.pipe()
        r_block, w_block = os.pipe()
        self.addCleanup(os.close, r_info)
        self.addCleanup(os.close, w_info)
        self.addCleanup(os.close, r_block)
        self.addCleanup(os.close, w_block)
        os.write(w_info, b'{"no_child_pid": 1}\n')
        net = agent_network.SlirpNetwork()
        self.addCleanup(net.close)
        with self.assertRaises(AgentBoxUnavailable) as ctx:
            net.attach(r_info, w_block)
        self.assertIn("bwrap did not report the box", str(ctx.exception))

    def test_attach_proc_ns_error(self):
        r_info, w_info = os.pipe()
        r_block, w_block = os.pipe()
        self.addCleanup(os.close, r_info)
        self.addCleanup(os.close, w_info)
        self.addCleanup(os.close, r_block)
        self.addCleanup(os.close, w_block)
        os.write(w_info, b'{"child-pid": 987654}\n')
        net = agent_network.SlirpNetwork()
        self.addCleanup(net.close)
        with mock.patch.object(agent_network.os, "open", side_effect=OSError(2, "No such file")):
            with self.assertRaises(AgentBoxUnavailable) as ctx:
                net.attach(r_info, w_block)
        self.assertIn("the box's network namespace is unreachable", str(ctx.exception))

    def test_attach_missing_tools(self):
        r_info, w_info = os.pipe()
        r_block, w_block = os.pipe()
        self.addCleanup(os.close, r_info)
        self.addCleanup(os.close, w_info)
        self.addCleanup(os.close, r_block)
        self.addCleanup(os.close, w_block)
        os.write(w_info, b'{"child-pid": 987654}\n')
        net = agent_network.SlirpNetwork()
        self.addCleanup(net.close)
        with mock.patch.object(agent_network.os, "open", return_value=123), \
                mock.patch.object(agent_network.fcntl, "ioctl", return_value=124), \
                mock.patch.object(agent_network.shutil, "which", return_value=None):
            with self.assertRaises(AgentBoxUnavailable) as ctx:
                net.attach(r_info, w_block)
        self.assertIn("slirp4netns, nsenter or ip is not installed", str(ctx.exception))

    def test_attach_slirp_popen_fails(self):
        r_info, w_info = os.pipe()
        r_block, w_block = os.pipe()
        self.addCleanup(os.close, r_info)
        self.addCleanup(os.close, w_info)
        self.addCleanup(os.close, r_block)
        self.addCleanup(os.close, w_block)
        os.write(w_info, b'{"child-pid": 987654}\n')
        net = agent_network.SlirpNetwork()
        self.addCleanup(net.close)
        with mock.patch.object(agent_network.os, "open", return_value=123), \
                mock.patch.object(agent_network.fcntl, "ioctl", return_value=124), \
                mock.patch.object(agent_network.shutil, "which", return_value="/bin/tool"), \
                mock.patch.object(agent_network.subprocess, "Popen", side_effect=OSError(13, "Permission denied")):
            with self.assertRaises(AgentBoxUnavailable) as ctx:
                net.attach(r_info, w_block)
        self.assertIn("slirp4netns did not start", str(ctx.exception))

    def test_attach_slirp_not_ready(self):
        r_info, w_info = os.pipe()
        r_block, w_block = os.pipe()
        self.addCleanup(os.close, r_info)
        self.addCleanup(os.close, w_info)
        self.addCleanup(os.close, r_block)
        self.addCleanup(os.close, w_block)
        os.write(w_info, b'{"child-pid": 987654}\n')
        net = agent_network.SlirpNetwork()
        self.addCleanup(net.close)
        fake_proc = mock.Mock()
        fake_proc.poll.return_value = None
        with mock.patch.object(agent_network.os, "open", return_value=123), \
                mock.patch.object(agent_network.fcntl, "ioctl", return_value=124), \
                mock.patch.object(agent_network.shutil, "which", return_value="/bin/tool"), \
                mock.patch.object(agent_network.subprocess, "Popen", return_value=fake_proc), \
                mock.patch.object(agent_network, "_read_until", side_effect=[b'{"child-pid": 987654}', b""]):
            with self.assertRaises(AgentBoxUnavailable) as ctx:
                net.attach(r_info, w_block)
        self.assertIn("slirp4netns did not configure the box's network", str(ctx.exception))

    def test_close_lan_route_failures(self):
        net = agent_network.SlirpNetwork()
        self.addCleanup(net.close)

        fail_res = subprocess.CompletedProcess([], 1, stdout="", stderr="error")
        ok_res = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with mock.patch.object(agent_network.subprocess, "run", return_value=fail_res):
            with self.assertRaises(AgentBoxUnavailable) as ctx:
                net._close_lan("/bin/nsenter", "/bin/ip", 1, 2)
            self.assertIn("cannot be set", str(ctx.exception))

        def fake_run(argv, **kwargs):
            if argv[-3:] == ["-4", "route", "show"]:
                return subprocess.CompletedProcess([], 0, stdout="unreachable 10.0.0.0/8\n")
            return ok_res

        with mock.patch.object(agent_network.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(AgentBoxUnavailable) as ctx:
                net._close_lan("/bin/nsenter", "/bin/ip", 1, 2)
            self.assertIn("the box's LAN routes are not all in place", str(ctx.exception))

    def test_close_lan_ipv6_failures(self):
        net = agent_network.SlirpNetwork()
        self.addCleanup(net.close)

        full_routes = "\n".join(f"unreachable {r}" for r in LAN_RANGES) + "\n"

        def fake_run_flush_fail(argv, **kwargs):
            if argv[-3:] == ["-4", "route", "show"]:
                return subprocess.CompletedProcess([], 0, stdout=full_routes)
            if "-6" in argv and "flush" in argv:
                return subprocess.CompletedProcess([], 1, stdout="", stderr="err")
            return subprocess.CompletedProcess([], 0, stdout="")

        with mock.patch.object(agent_network.subprocess, "run", side_effect=fake_run_flush_fail):
            with self.assertRaises(AgentBoxUnavailable) as ctx:
                net._close_lan("/bin/nsenter", "/bin/ip", 1, 2)
            self.assertIn("the box's IPv6 cannot be closed", str(ctx.exception))

        def fake_run_inet6_remains(argv, **kwargs):
            if "-4" in argv and "route" in argv and "show" in argv:
                return subprocess.CompletedProcess([], 0, stdout=full_routes)
            if "-6" in argv and "addr" in argv and "show" in argv:
                return subprocess.CompletedProcess([], 0, stdout="inet6 fe80::1/64 scope link\n")
            if "-6" in argv and "route" in argv and "show" in argv:
                return subprocess.CompletedProcess([], 0, stdout="unreachable default\n")
            return subprocess.CompletedProcess([], 0, stdout="")

        with mock.patch.object(agent_network.subprocess, "run", side_effect=fake_run_inet6_remains):
            with self.assertRaises(AgentBoxUnavailable) as ctx:
                net._close_lan("/bin/nsenter", "/bin/ip", 1, 2)
            self.assertIn("the box's IPv6 is not closed", str(ctx.exception))

    def test_slirp_close_timeout_expired(self):
        net = agent_network.SlirpNetwork()
        fake_slirp = mock.Mock()
        fake_slirp.poll.return_value = None
        fake_slirp.wait.side_effect = [subprocess.TimeoutExpired(["slirp"], 5), None]
        net.slirp = fake_slirp
        net.close()
        fake_slirp.kill.assert_called_once()
        self.assertEqual(fake_slirp.wait.call_count, 2)

    def test_slirp_close_bad_fds(self):
        net = agent_network.SlirpNetwork()
        net._fds = [-1]
        net.close()
        self.assertEqual(net._fds, [])

    def test_kill_process_lookup_error_and_streams(self):
        fake_proc = mock.Mock()
        fake_proc.kill.side_effect = ProcessLookupError
        fake_stdin = mock.Mock()
        fake_proc.stdin = fake_stdin
        fake_proc.stdout = None
        fake_proc.stderr = None
        agent_network._kill(fake_proc, own_group=False)
        fake_stdin.close.assert_called_once()
        fake_proc.wait.assert_called_once()

    def test_start_boxed_popen_exception_cleanup(self):
        spec = BoxSpec(network=NETWORK_SLIRP)
        with mock.patch.object(agent_network.subprocess, "Popen", side_effect=RuntimeError("popen error")):
            with self.assertRaises(RuntimeError):
                start_boxed(spec, ["true"])


@require_slirp
class RealSlirpNetworkTests(unittest.TestCase):
    def run_boxed(self, script, timeout=40):
        spec = BoxSpec(network=NETWORK_SLIRP, system=host_system_layout(), host_home=Path.home())
        boxed = start_boxed(spec, ["/bin/bash", "-c", script], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, start_new_session=True)
        try:
            output, _ = boxed.process.communicate(timeout=timeout)
        finally:
            boxed.close()
        self.assertIsNotNone(boxed.network.slirp.poll(), "slirp4netns outlived the box")
        return output

    def test_every_lan_range_is_unreachable_before_the_command_runs(self):
        output = self.run_boxed("ip -4 route show")
        unreachable = {line.split()[1] for line in output.splitlines() if line.startswith("unreachable ")}
        self.assertEqual(unreachable, set(LAN_RANGES))
        self.assertIn("default via 10.0.2.2", output)

    def test_no_ipv6_out_of_the_box(self):
        output = self.run_boxed("ip -6 addr show dev tap0; echo ROUTES; ip -6 route show")
        addresses, routes = output.split("ROUTES")
        self.assertNotIn("inet6", addresses)
        self.assertTrue(any(line.startswith(("unreachable default", "unreachable ::/0"))
                            for line in routes.splitlines()), routes)

    def test_host_loopback_is_closed(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(0.2)
            port = listener.getsockname()[1]
            accepted = []

            def accept():
                try:
                    accepted.append(listener.accept())
                except OSError:
                    pass

            output = self.run_boxed(
                f"(exec 3<>/dev/tcp/10.0.2.2/{port}) 2>&1 && echo CONNECTED; "
                f"(exec 3<>/dev/tcp/127.0.0.1/{port}) 2>&1 && echo CONNECTED-LO; "
                "(exec 3<>/dev/tcp/192.168.1.1/80) 2>&1 && echo CONNECTED-LAN; "
                "(exec 3<>/dev/tcp/169.254.169.254/80) 2>&1 && echo CONNECTED-META; true"
            )
            worker = threading.Thread(target=accept)
            worker.start()
            worker.join()
        self.assertNotIn("CONNECTED", output)
        self.assertEqual(accepted, [])

    def test_dns_comes_from_slirp_and_the_host_resolver_is_untouched(self):
        before = Path("/etc/resolv.conf").read_bytes() if Path("/etc/resolv.conf").exists() else None
        output = self.run_boxed("cat /etc/resolv.conf")
        self.assertEqual(output.strip(), f"nameserver {SLIRP_DNS}")
        after = Path("/etc/resolv.conf").read_bytes() if Path("/etc/resolv.conf").exists() else None
        self.assertEqual(before, after)

    def test_dns_directory_is_removed_after_the_box(self):
        created = []
        real_mkdtemp = tempfile.mkdtemp

        def tracking_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            created.append(path)
            return path

        with mock.patch.object(agent_network.tempfile, "mkdtemp", side_effect=tracking_mkdtemp):
            self.run_boxed("true")
        self.assertEqual(len(created), 1)
        self.assertFalse(os.path.exists(created[0]))


if __name__ == "__main__":
    unittest.main()
