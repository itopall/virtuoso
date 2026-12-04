"""agent-box: the bwrap box spec, its command line, the host check, the
VIRTUOSO_AGENT_BOX setting and its preflight (virtuoso/agent_box.py)."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from env_guards import require_bwrap

from virtuoso import agent_box
from virtuoso.agent_box import (
    EPHEMERAL_HOME,
    NETWORK_NONE,
    NETWORK_SLIRP,
    AgentBoxPolicy,
    AgentBoxUnavailable,
    BoxAvailability,
    BoxSpec,
    BoxSpecError,
    SystemEntry,
    box_available,
    box_environment,
    bwrap_argv,
    host_system_layout,
    toolchain_paths,
)
from virtuoso.configuration import ConfigurationError, Settings
from virtuoso.core.pilot import PilotCheckStatus
from virtuoso.pilot_operations import run_host_preflight

HOST_HOME = Path("/home/operator")
PROJECTS = Path("/srv/projects")
WORKTREE = PROJECTS / ".virtuoso" / "worktrees" / "demo" / "task_1" / "attempt-1"
RUN_HOME = PROJECTS / ".virtuoso" / "agent-homes" / "runs" / "claude-1"
SYSTEM = (SystemEntry("/usr"), SystemEntry("/etc"), SystemEntry("/bin", "usr/bin"))


def spec(**changes):
    values = dict(
        home=RUN_HOME, writable=(WORKTREE,), read_only=(HOST_HOME / ".local/bin",),
        workdir=WORKTREE, sealed=(PROJECTS,), openings=(WORKTREE, RUN_HOME),
        protected=(Path("/run/virtuoso"),), host_home=HOST_HOME, system=SYSTEM,
    )
    values.update(changes)
    return BoxSpec(**values)


def binds(argv):
    found = []
    for index, item in enumerate(argv):
        if item in ("--bind", "--ro-bind"):
            found.append((item, argv[index + 1], argv[index + 2]))
    return found


class BwrapArgvTests(unittest.TestCase):
    def test_nothing_secret_is_under_any_bind(self):
        argv = bwrap_argv(spec(), ["claude"])
        for _, source, _ in binds(argv):
            for secret in (HOST_HOME, Path("/run/virtuoso"), Path("/run/user") / str(os.getuid()),
                           Path("/tmp"), PROJECTS, PROJECTS / ".virtuoso", PROJECTS / "other"):
                # A bind at or above a secret would show it in the box.
                self.assertFalse(Path(source) == secret or Path(source) in secret.parents, (source, secret))

    def test_the_network_namespace_is_never_the_hosts(self):
        for network in (NETWORK_NONE, NETWORK_SLIRP):
            self.assertIn("--unshare-net", bwrap_argv(spec(network=network), ["x"]))
        with self.assertRaises(BoxSpecError):
            bwrap_argv(spec(network="host"), ["x"])

    def test_namespaces_and_lifetime(self):
        argv = bwrap_argv(spec(), ["x"])
        for flag in ("--unshare-pid", "--unshare-ipc", "--unshare-uts", "--die-with-parent", "--new-session"):
            self.assertIn(flag, argv)
        self.assertNotIn("--share-net", argv)

    def test_workspace_and_home_writable_toolchains_read_only(self):
        found = binds(bwrap_argv(spec(), ["x"]))
        self.assertIn(("--bind", str(WORKTREE), str(WORKTREE)), found)
        self.assertIn(("--bind", str(RUN_HOME), str(RUN_HOME)), found)
        self.assertIn(("--ro-bind", str(HOST_HOME / ".local/bin"), str(HOST_HOME / ".local/bin")), found)

    def test_system_symlinks_are_recreated_and_virtuoso_config_hidden(self):
        with mock.patch.object(agent_box.os.path, "isdir", side_effect=lambda p: str(p) == "/etc/virtuoso"):
            argv = bwrap_argv(spec(), ["x"])
        self.assertIn(["--symlink", "usr/bin", "/bin"], [argv[i:i + 3] for i in range(len(argv))])
        etc = argv.index("/etc")
        hidden = argv.index("/etc/virtuoso")
        self.assertEqual(argv[hidden - 1], "--tmpfs")
        self.assertGreater(hidden, etc, "the tmpfs must cover /etc/virtuoso after /etc is bound")

    def test_claude_code_managed_settings_are_hidden(self):
        # #173: the host's managed settings carry hooks that fail closed in the box.
        with mock.patch.object(agent_box.os.path, "isdir", side_effect=lambda p: str(p) == "/etc/claude-code"):
            argv = bwrap_argv(spec(), ["x"])
        hidden = argv.index("/etc/claude-code")
        self.assertEqual(argv[hidden - 1], "--tmpfs")
        self.assertGreater(hidden, argv.index("/etc"))

    def test_fresh_proc_dev_and_tmp_come_before_the_binds(self):
        argv = bwrap_argv(spec(), ["x"])
        first_bind = argv.index("--bind")
        for item in ("/proc", "/dev", "/tmp"):
            self.assertLess(argv.index(item), first_bind)

    def test_parents_are_bound_before_children(self):
        git_dir = WORKTREE / ".git"
        argv = bwrap_argv(spec(read_only=(git_dir,)), ["x"])
        self.assertLess(argv.index(str(WORKTREE)), argv.index(str(git_dir)))

    def test_protected_paths_cannot_be_bound(self):
        for path in (Path("/"), Path("/tmp"), HOST_HOME, Path("/run/virtuoso"),
                     Path("/run/user") / str(os.getuid()), Path("/home")):
            with self.subTest(path=path), self.assertRaises(BoxSpecError):
                bwrap_argv(spec(read_only=(path,)), ["x"])

    def test_inside_the_projects_root_only_the_openings_can_be_bound(self):
        for path in (PROJECTS, PROJECTS / "other-project", PROJECTS / ".virtuoso",
                     PROJECTS / ".virtuoso" / "projects", WORKTREE.parent):
            with self.subTest(path=path), self.assertRaises(BoxSpecError):
                bwrap_argv(spec(read_only=(path,)), ["x"])
        bwrap_argv(spec(read_only=(WORKTREE / ".git",)), ["x"])

    def test_invalid_specs(self):
        with self.assertRaises(BoxSpecError):
            bwrap_argv(spec(box_dirs=(Path("/var/log"),)), ["x"])
        with self.assertRaises(BoxSpecError):
            bwrap_argv(spec(writable=(Path("relative"),)), ["x"])
        with self.assertRaises(BoxSpecError):
            bwrap_argv(spec(), [])
        with self.assertRaises(BoxSpecError):
            bwrap_argv(spec(read_only=(WORKTREE,)), ["x"])

    def test_command_and_workdir(self):
        argv = bwrap_argv(spec(), ["claude", "-p", "hi"])
        self.assertEqual(argv[-6:], ["--chdir", str(WORKTREE), "--", "claude", "-p", "hi"])

    def test_a_box_without_home_gets_an_ephemeral_one(self):
        argv = bwrap_argv(spec(home=None, openings=(WORKTREE,), workdir=None), ["x"])
        self.assertEqual(argv[argv.index("--dir") + 1], EPHEMERAL_HOME)
        self.assertEqual(argv[argv.index("--chdir") + 1], EPHEMERAL_HOME)
        self.assertLess(argv.index("/tmp"), argv.index("--dir"))


class BoxEnvironmentTests(unittest.TestCase):
    def test_the_policy_environment_passes_as_it_is(self):
        built = {"PATH": "/usr/bin", "HOME": str(RUN_HOME), "HTTPS_PROXY": "http://p:3128",
                 "https_proxy": "http://p:3128", "NO_PROXY": "localhost",
                 "ANTHROPIC_API_KEY": "k", "TMPDIR": "/var/tmp"}
        environment = box_environment(spec(), built)
        self.assertEqual(environment, {**built, "TMPDIR": "/tmp"})

    def test_a_box_without_home_points_home_into_the_box(self):
        environment = box_environment(spec(home=None), {"HOME": "/var/lib/virtuoso"})
        self.assertEqual(environment["HOME"], EPHEMERAL_HOME)


class ToolchainTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.node = self.home / ".nvm/versions/node/v22.1.0/bin/node"
        self.node.parent.mkdir(parents=True)
        self.node.write_text("")
        (self.home / ".nvm/versions/node/v20.0.0").mkdir(parents=True)
        (self.home / ".local/bin").mkdir(parents=True)

    def test_only_the_node_version_in_use_is_bound(self):
        paths = toolchain_paths(None, self.home, node=str(self.node))
        self.assertIn(self.home / ".nvm/versions/node/v22.1.0", paths)
        self.assertNotIn(self.home / ".nvm", paths)
        self.assertFalse(any("v20" in str(path) for path in paths))

    def test_an_executable_elsewhere_under_home_is_bound_as_its_resolved_file(self):
        target = self.home / "tools/claude-2.0/claude"
        target.parent.mkdir(parents=True)
        target.write_text("")
        (self.home / ".local/bin/claude").symlink_to(target)
        paths = toolchain_paths(str(self.home / ".local/bin/claude"), self.home)
        self.assertIn(target, paths)

    def test_executables_outside_home_add_nothing(self):
        self.assertEqual(toolchain_paths("/usr/bin/true", self.home), (self.home / ".local/bin",))


class BoxAvailabilityTests(unittest.TestCase):
    def test_missing_bwrap(self):
        with mock.patch.object(agent_box.shutil, "which", return_value=None):
            self.assertEqual(box_available().reason, "bwrap is not installed")

    def test_bwrap_that_cannot_build_a_box(self):
        failed = subprocess.CompletedProcess([], 1, b"", b"setting up uid map: Permission denied\n")
        with mock.patch.object(agent_box.shutil, "which", return_value="/usr/bin/bwrap"), \
                mock.patch.object(agent_box.subprocess, "run", return_value=failed):
            availability = box_available()
        self.assertFalse(availability.available)
        self.assertIn("Permission denied", availability.reason)

    def test_slirp_network_needs_slirp4netns(self):
        ok = subprocess.CompletedProcess([], 0, b"", b"")
        which = {"bwrap": "/usr/bin/bwrap", "slirp4netns": None}
        with mock.patch.object(agent_box.shutil, "which", side_effect=which.get), \
                mock.patch.object(agent_box.subprocess, "run", return_value=ok):
            self.assertTrue(box_available(NETWORK_NONE).available)
            self.assertEqual(box_available(NETWORK_SLIRP).reason, "slirp4netns is not installed")

    def test_unknown_network(self):
        self.assertFalse(box_available("host").available)


class AgentBoxPolicyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.projects = root / "projects"
        self.workspace = self.projects / ".virtuoso" / "worktrees" / "t"
        self.workspace.mkdir(parents=True)
        self.home = self.projects / ".virtuoso" / "agent-homes" / "runs" / "claude-x"
        self.home.mkdir(parents=True)
        self.host_home = root / "host-home"
        self.host_home.mkdir()

    def policy(self, mode="required", available=True):
        return AgentBoxPolicy(
            mode, projects_root=self.projects, control_socket=Path("/run/virtuoso/control.sock"),
            host_home=self.host_home,
            probe=lambda network: BoxAvailability(available, "" if available else "no userns"),
        )

    def test_off_gives_no_box(self):
        self.assertIsNone(self.policy("off").box_for("claude", self.workspace, read_only=False))

    def test_required_but_unavailable_refuses(self):
        with self.assertRaises(AgentBoxUnavailable) as caught:
            self.policy(available=False).box_for("claude", self.workspace, read_only=False)
        self.assertIn("no userns", str(caught.exception))

    @require_bwrap
    def test_required_builds_a_sealed_spec(self):
        built = self.policy().box_for("claude", self.workspace, read_only=False, home=self.home)
        self.assertEqual(built.sealed, (self.projects,))
        self.assertEqual(set(built.openings), {self.workspace, self.home})
        self.assertIn(Path("/run/virtuoso"), built.protected)
        self.assertEqual(built.writable, (self.workspace,))

    @require_bwrap
    def test_shared_mode_git_directory_is_read_only_and_a_linked_one_refused(self):
        (self.workspace / ".git").mkdir()
        built = self.policy().box_for(None, self.workspace, read_only=False)
        self.assertIn(self.workspace / ".git", built.read_only)
        (self.workspace / ".git").rmdir()
        (self.workspace / ".git").symlink_to(self.host_home)
        with self.assertRaises(AgentBoxUnavailable):
            self.policy().box_for(None, self.workspace, read_only=False)

    @require_bwrap
    def test_a_workspace_outside_the_openings_is_refused(self):
        other = self.projects / "other"
        other.mkdir()
        with mock.patch.object(agent_box, "git_metadata_binds", return_value=()):
            built = self.policy().box_for(None, other, read_only=True)
        self.assertIn(other, built.openings)  # the task's own project is its opening
        with self.assertRaises(BoxSpecError):
            bwrap_argv(BoxSpec(**{**built.__dict__, "read_only": (self.projects / "third",)}), ["x"])

    def test_unknown_mode(self):
        with self.assertRaises(ValueError):
            AgentBoxPolicy("maybe")


class AgentBoxSettingTests(unittest.TestCase):
    def settings(self, **extra):
        with tempfile.TemporaryDirectory() as tmp:
            return Settings.from_environment(
                {"VIRTUOSO_REPOSITORY_ROOT": tmp, "VIRTUOSO_PROJECTS_ROOT": tmp, **extra}
            )

    def test_off_by_default(self):
        settings = self.settings()
        self.assertEqual(settings.agent_box, "off")
        self.assertEqual(settings.sanitized_summary()["agent_box"], "off")

    def test_required_and_invalid_values(self):
        self.assertEqual(self.settings(VIRTUOSO_AGENT_BOX="required").agent_box, "required")
        for value in ("on", "maybe", "true"):
            with self.subTest(value=value), self.assertRaises(ConfigurationError):
                self.settings(VIRTUOSO_AGENT_BOX=value)

    def test_required_needs_the_allowlist_environment(self):
        with self.assertRaises(ConfigurationError):
            self.settings(VIRTUOSO_AGENT_BOX="required", VIRTUOSO_AGENT_ENV_MODE="insecure-legacy-inherit")


class AgentBoxPreflightTests(unittest.TestCase):
    def check(self, mode, available):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings.from_environment(
                {"VIRTUOSO_REPOSITORY_ROOT": tmp, "VIRTUOSO_PROJECTS_ROOT": tmp, "VIRTUOSO_AGENT_BOX": mode}
            )
            report = run_host_preflight(
                settings, minimum_free_gb=0, hard_fail_free_gb=0,
                box_probe=lambda network: BoxAvailability(available, "" if available else "no userns"),
            )
        return report, next(item for item in report.checks if item.name == "agent_box")

    def test_required_and_available_passes(self):
        _, check = self.check("required", True)
        self.assertEqual(check.status, PilotCheckStatus.PASS)

    def test_required_but_unavailable_fails_the_preflight(self):
        report, check = self.check("required", False)
        self.assertEqual(check.status, PilotCheckStatus.FAIL)
        self.assertEqual(report.status, PilotCheckStatus.FAIL)
        self.assertIn("no userns", check.details["reason"])

    def test_off_is_reported(self):
        _, check = self.check("off", False)
        self.assertEqual(check.status, PilotCheckStatus.PASS)
        self.assertEqual(check.details["mode"], "off")
        self.assertIn("VIRTUOSO_AGENT_BOX=off → ajan dosya sistemi ve ağ izolasyonu yok", check.summary)


@require_bwrap
class RealBoxTests(unittest.TestCase):
    """The box as bwrap builds it on this host."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.host_home = root / "host-home"
        (self.host_home / ".ssh").mkdir(parents=True)
        (self.host_home / ".ssh" / "id_ed25519").write_text("HOST-SECRET")
        self.projects = root / "projects"
        self.workspace = self.projects / ".virtuoso" / "worktrees" / "task"
        self.workspace.mkdir(parents=True)
        (self.projects / "other").mkdir()
        (self.projects / "other" / "secret.txt").write_text("OTHER-PROJECT")
        (self.projects / ".virtuoso" / "state.json").write_text("DAEMON-STATE")
        self.home = self.projects / ".virtuoso" / "agent-homes" / "runs" / "claude-x"
        self.home.mkdir(parents=True)
        self.outside = root / "outside.txt"
        self.outside.write_text("OUTSIDE")

    def run_boxed(self, script, *, read_only=False, home=True):
        policy = AgentBoxPolicy(
            "required", projects_root=self.projects, control_socket=Path("/run/virtuoso/control.sock"),
            host_home=self.host_home, network=NETWORK_NONE,
            probe=lambda network: BoxAvailability(True),
        )
        built = policy.box_for(None, self.workspace, read_only=read_only, home=self.home if home else None)
        argv = bwrap_argv(built, ["/bin/sh", "-c", script])
        environment = box_environment(built, {"PATH": "/usr/bin:/bin", "HOME": str(self.home)})
        return subprocess.run(argv, env=environment, capture_output=True, text=True, timeout=30)

    def test_only_the_workspace_and_home_are_visible(self):
        script = (
            f"cat {self.host_home}/.ssh/id_ed25519; cat {self.projects}/other/secret.txt; "
            f"cat {self.projects}/.virtuoso/state.json; cat {self.outside}; "
            f"ls /run/virtuoso; ls /run/user/{os.getuid()}; ls /tmp; "
            "echo WROTE > out.txt; echo HOME=$HOME; echo net:; cat /proc/net/dev | wc -l"
        )
        result = self.run_boxed(script)
        for secret in ("HOST-SECRET", "OTHER-PROJECT", "DAEMON-STATE", "OUTSIDE"):
            self.assertNotIn(secret, result.stdout)
        self.assertEqual((self.workspace / "out.txt").read_text(), "WROTE\n")
        self.assertIn(f"HOME={self.home}", result.stdout)
        # Only the loopback interface exists: header (2 lines) + lo.
        self.assertTrue(result.stdout.rstrip().endswith("3"), result.stdout)

    def test_read_only_workspace_cannot_be_written(self):
        result = self.run_boxed("echo X > out.txt", read_only=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.workspace / "out.txt").exists())

    def test_shared_git_directory_is_read_only(self):
        (self.workspace / ".git").mkdir()
        (self.workspace / ".git" / "config").write_text("[core]\n")
        result = self.run_boxed("echo '[core] hooksPath=/x' >> .git/config; echo ok > file")
        self.assertEqual((self.workspace / ".git" / "config").read_text(), "[core]\n")
        self.assertEqual((self.workspace / "file").read_text(), "ok\n", result.stderr)

    def test_etc_virtuoso_would_be_hidden(self):
        layout = {entry.path for entry in host_system_layout()}
        self.assertIn("/etc", layout)
        argv = bwrap_argv(BoxSpec(system=host_system_layout(), host_home=self.host_home),
                          ["/bin/sh", "-c", "ls -A /etc/virtuoso 2>/dev/null | wc -l"])
        if os.path.isdir("/etc/virtuoso"):
            self.assertIn("/etc/virtuoso", argv)
            result = subprocess.run(argv, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.stdout.strip(), "0")

    def test_claude_code_managed_settings_are_absent(self):
        # #173: Claude Code's managed settings (/etc/claude-code) override the
        # run home's empty settings; the box must not show them.
        if not os.path.isdir("/etc/claude-code"):
            self.skipTest("no /etc/claude-code on this host")
        result = self.run_boxed(
            "ls -A /etc/claude-code | wc -l; if test -e /etc/claude-code/managed-settings.json; then echo VISIBLE; fi"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "0")


class BoxEvidenceModelTests(unittest.TestCase):
    def test_allowed_sets_match_agent_box_constants(self):
        from virtuoso.agent_box import AGENT_BOX_MODES, NETWORKS
        from virtuoso.core.models import BOX_EVIDENCE_MODES, BOX_EVIDENCE_NETWORKS

        self.assertEqual(BOX_EVIDENCE_MODES, AGENT_BOX_MODES)
        self.assertEqual(BOX_EVIDENCE_NETWORKS, NETWORKS)

    def test_valid_boxed_and_unboxed_round_trip(self):
        from virtuoso.core.models import BoxEvidence, ExecutionResult

        boxed = BoxEvidence(
            box_mode="required",
            boxed=True,
            box_runtime="bwrap",
            box_network="slirp",
            run_home_isolated=True,
            codex_boxed_network=True,
        )
        self.assertEqual(BoxEvidence.from_dict(boxed.to_dict()), boxed)

        unboxed_ev = BoxEvidence(
            box_mode="off",
            boxed=False,
            box_runtime=None,
            box_network=None,
            run_home_isolated=False,
        )
        self.assertEqual(BoxEvidence.from_dict(unboxed_ev.to_dict()), unboxed_ev)

        res = ExecutionResult(True, "codex", 0, box_evidence=boxed)
        self.assertEqual(res.to_dict()["box_evidence"], boxed.to_dict())

    def test_rejects_paths_unknown_values_and_inconsistent_fields(self):
        from virtuoso.core.models import BoxEvidence

        invalid_kwargs = [
            dict(box_mode="invalid", boxed=False, box_runtime=None, box_network=None, run_home_isolated=False),
            dict(box_mode="required", boxed=True, box_runtime="/usr/bin/bwrap", box_network="slirp", run_home_isolated=True),
            dict(box_mode="required", boxed=True, box_runtime="bwrap", box_network="/tmp/net", run_home_isolated=True),
            dict(box_mode="required", boxed=True, box_runtime=None, box_network="slirp", run_home_isolated=True),
            dict(box_mode="required", boxed=True, box_runtime="bwrap", box_network=None, run_home_isolated=True),
            dict(box_mode="off", boxed=False, box_runtime="bwrap", box_network=None, run_home_isolated=False),
            dict(box_mode="off", boxed=False, box_runtime=None, box_network="slirp", run_home_isolated=False),
        ]
        for kwargs in invalid_kwargs:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                BoxEvidence(**kwargs)

        with self.assertRaises(ValueError):
            BoxEvidence.from_dict({
                "schema_version": 1,
                "box_mode": "required",
                "boxed": True,
                "box_runtime": "bwrap",
                "box_network": "slirp",
                "run_home_isolated": True,
                "run_home_path": "/tmp/leaked-path",
            })

    def test_run_state_and_validation_check_validate_and_preserve_legacy_none(self):
        from virtuoso.core.models import BoxEvidence, RunState, ValidationCheckResult

        legacy_run = RunState.from_dict({
            "run_id": "run_1", "task_id": "task_1", "attempt": 1, "agent": "codex", "status": "succeeded",
        })
        self.assertIsNone(legacy_run.box_evidence)

        legacy_check = ValidationCheckResult.from_dict({
            "name": "pytest", "status": "passed", "exit_code": 0, "duration_seconds": 0.1,
        })
        self.assertIsNone(legacy_check.box_evidence)

        valid = BoxEvidence("required", True, "bwrap", "slirp", True).to_dict()
        run = RunState.from_dict({
            "run_id": "run_2", "task_id": "task_1", "attempt": 1, "agent": "codex",
            "status": "succeeded", "box_evidence": valid,
        })
        self.assertEqual(run.box_evidence, valid)

        check = ValidationCheckResult("pytest", "passed", 0, 0.1, box_evidence=valid)
        self.assertEqual(check.to_dict()["box_evidence"], valid)

        bad = {**valid, "box_runtime": "/usr/bin/bwrap"}
        with self.assertRaises(ValueError):
            RunState.from_dict({
                "run_id": "run_3", "task_id": "task_1", "attempt": 1, "agent": "codex",
                "status": "succeeded", "box_evidence": bad,
            })
        with self.assertRaises(ValueError):
            ValidationCheckResult("pytest", "passed", 0, 0.1, box_evidence=bad)
        with self.assertRaises(ValueError):
            ValidationCheckResult.from_dict({
                "name": "pytest", "status": "passed", "exit_code": 0, "duration_seconds": 0.1,
                "box_evidence": bad,
            })


if __name__ == "__main__":
    unittest.main()
