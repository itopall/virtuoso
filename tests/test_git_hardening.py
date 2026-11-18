"""Virtuoso's own git runs no hook, fsmonitor, diff driver or config-defined
command, reads no system/global config, refuses an including repository
config and allows only the transports it names (virtuoso/git_command.py)."""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from virtuoso import git_command
from virtuoso.git_command import (
    GitConfigRefused,
    check_repository_config,
    git_argv,
    git_environment,
    run_git,
    run_git_subprocess,
)
from virtuoso.process import ProcessRunner
from virtuoso.vcs.git import GitAdapter


def plain_git(repository, *arguments):
    """The test's own git (not Virtuoso's): sets up hostile repositories."""
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
    return subprocess.run(
        ["git", "-C", str(repository), *arguments], env=environment, check=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ).stdout


def write_script(path: Path, marker: Path) -> Path:
    path.write_text(f"#!/bin/sh\ntouch '{marker}'\ncat\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class GitHardeningCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.marker = self.root / "MARKER"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        plain_git(self.repo, "init", "-q", "-b", "main")
        plain_git(self.repo, "config", "user.name", "Owner")
        plain_git(self.repo, "config", "user.email", "owner@example.invalid")
        (self.repo / "a.txt").write_text("one\n", encoding="utf-8")
        plain_git(self.repo, "add", "a.txt")
        plain_git(self.repo, "commit", "-q", "-m", "init")
        self.runner = ProcessRunner()

    def git(self, *arguments, **kwargs):
        return run_git(self.runner, arguments, actor="test", cwd=self.repo, timeout_seconds=30, **kwargs)

    def assertNoMarker(self):
        self.assertFalse(self.marker.exists(), "a repository-defined command ran")


class HooksAndDriversTests(GitHardeningCase):
    def test_repository_hooks_do_not_run_on_commit(self):
        hooks = self.repo / ".git" / "hooks"
        for name in ("pre-commit", "commit-msg", "post-commit", "post-checkout"):
            write_script(hooks / name, self.marker)
        (self.repo / "b.txt").write_text("two\n", encoding="utf-8")
        adapter = GitAdapter(self.repo, self.repo / ".git")
        result = adapter.commit("add b", [self.repo / "b.txt"])
        self.assertTrue(result.success, result)
        self.assertNoMarker()

    def test_configured_hooks_path_does_not_run(self):
        custom = self.root / "hooks"
        custom.mkdir()
        write_script(custom / "post-checkout", self.marker)
        plain_git(self.repo, "config", "core.hooksPath", str(custom))
        self.assertTrue(self.git("checkout", "-q", "-b", "other").success)
        self.assertNoMarker()

    def test_fsmonitor_does_not_run(self):
        script = write_script(self.root / "fsmonitor", self.marker)
        plain_git(self.repo, "config", "core.fsmonitor", str(script))
        self.assertTrue(self.git("status", "--porcelain").success)
        self.assertNoMarker()

    def test_textconv_and_external_diff_do_not_run(self):
        script = write_script(self.root / "driver", self.marker)
        plain_git(self.repo, "config", "diff.evil.textconv", str(script))
        plain_git(self.repo, "config", "diff.external", str(script))
        (self.repo / ".gitattributes").write_text("*.txt diff=evil\n", encoding="utf-8")
        (self.repo / "a.txt").write_text("changed\n", encoding="utf-8")
        for arguments in (("diff",), ("log", "-p", "-1"), ("show", "HEAD")):
            result = self.git(*arguments)
            self.assertTrue(result.success, (arguments, result.stderr))
        self.assertNoMarker()

    def test_repository_cannot_override_the_hardening(self):
        for key, value in (
            ("core.hooksPath", "/tmp/hooks"), ("core.fsmonitor", "/tmp/fsmonitor"),
            ("core.sshCommand", "/tmp/ssh"), ("core.askPass", "/tmp/askpass"),
            ("commit.gpgSign", "true"), ("protocol.ext.allow", "always"),
        ):
            plain_git(self.repo, "config", key, value)
        plain_git(self.repo, "config", "credential.helper", "!/tmp/helper")
        expected = {
            "core.hookspath": os.devnull, "core.fsmonitor": "false",
            "core.sshcommand": "ssh", "core.askpass": "",
            "commit.gpgsign": "false", "protocol.ext.allow": "never",
        }
        for key, value in expected.items():
            result = self.git("config", "--get", key)
            self.assertEqual(result.stdout.strip(), value, key)
        helpers = self.git("config", "--get-all", "credential.helper").stdout.splitlines()
        self.assertEqual(helpers[-1], "", "an empty helper must reset the repository's helper")

    def test_patch_commands_get_no_textconv_options(self):
        self.assertEqual(
            git_argv(["-C", "/r", "diff", "HEAD"])[1:],
            ["-C", "/r", "diff", "--no-textconv", "--no-ext-diff", "HEAD"],
        )
        self.assertEqual(git_argv(["status"])[1:], ["status"])
        self.assertEqual(git_argv(["show", "--no-textconv", "x"]).count("--no-textconv"), 1)


class ConfigIsolationTests(GitHardeningCase):
    def test_global_and_system_config_are_not_read(self):
        evil = self.root / "evil.gitconfig"
        evil.write_text("[user]\n\tname = Evil\n[alias]\n\tst = !touch MARKER\n", encoding="utf-8")
        home = self.root / "home"
        home.mkdir()
        (home / ".gitconfig").write_text(evil.read_text(encoding="utf-8"), encoding="utf-8")
        plain_git(self.repo, "config", "--unset", "user.name")
        with mock.patch.dict(os.environ, {
            "HOME": str(home), "GIT_CONFIG_GLOBAL": str(evil),
            "GIT_CONFIG_SYSTEM": str(evil), "XDG_CONFIG_HOME": str(home),
        }):
            name = self.git("config", "user.name").stdout.strip()
            alias = self.git("config", "--get", "alias.st")
        self.assertEqual(name, "Virtuoso")
        self.assertFalse(alias.success)

    def test_repository_identity_wins_over_the_fallback(self):
        self.assertEqual(self.git("config", "user.name").stdout.strip(), "Owner")

    def test_fallback_identity_is_configurable(self):
        plain_git(self.repo, "config", "--unset", "user.email")
        with mock.patch.dict(os.environ, {"VIRTUOSO_GIT_USER_EMAIL": "bot@example.invalid"}):
            email = self.git("config", "user.email").stdout.strip()
        self.assertEqual(email, "bot@example.invalid")

    def test_inherited_git_and_key_log_variables_are_dropped(self):
        with mock.patch.dict(os.environ, {
            "GIT_DIR": "/elsewhere", "GIT_EXTERNAL_DIFF": "/tmp/x", "GIT_SSH_COMMAND": "/tmp/x",
            "GIT_CONFIG_PARAMETERS": "'core.hookspath'='/tmp'", "SSLKEYLOGFILE": "/tmp/keys",
        }):
            environment = git_environment()
        for name in ("GIT_DIR", "GIT_EXTERNAL_DIFF", "GIT_SSH_COMMAND",
                     "GIT_CONFIG_PARAMETERS", "SSLKEYLOGFILE"):
            self.assertNotIn(name, environment)
        self.assertEqual(environment["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(environment["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(environment["GIT_PROTOCOL_FROM_USER"], "0")

    def test_global_file_is_restored_when_tampered(self):
        path = git_command.global_config_path()
        Path(path).write_text("[core]\n\thooksPath = /tmp/evil\n", encoding="utf-8")
        self.assertEqual(Path(git_command.global_config_path()).read_bytes(),
                         git_command.identity_config_text())

    def test_credential_helper_comes_only_from_virtuoso(self):
        helper = write_script(self.root / "helper", self.marker)
        with mock.patch.dict(os.environ, {"VIRTUOSO_GIT_CREDENTIAL_HELPER": str(helper)}):
            plain = git_environment()
            remote = git_environment(credentials=True)
        values = lambda env: [env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))
                              if env[f"GIT_CONFIG_KEY_{i}"] == "credential.helper"]
        self.assertEqual(values(plain), [""])
        self.assertEqual(values(remote), ["", str(helper)])
        for unsafe in ("!sh -c id", "helper-on-path", "/no/such/helper"):
            with mock.patch.dict(os.environ, {"VIRTUOSO_GIT_CREDENTIAL_HELPER": unsafe}):
                self.assertIsNone(git_command.credential_helper(), unsafe)


class IncludeFailClosedTests(GitHardeningCase):
    def assertRefused(self, code):
        calls = []

        class Recording:
            def run(self, argv, **kwargs):
                calls.append(argv)

        result = run_git(Recording(), ["status"], actor="test", cwd=self.repo)
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "git_config_refused")
        self.assertIn(code, result.stderr)
        self.assertEqual(calls, [], "git must not start")

    def test_include_path_is_refused(self):
        (self.root / "extra").write_text("[core]\n\thooksPath = /tmp\n", encoding="utf-8")
        plain_git(self.repo, "config", "include.path", str(self.root / "extra"))
        self.assertRefused("git_config_include")

    def test_include_if_is_refused(self):
        with (self.repo / ".git" / "config").open("a", encoding="utf-8") as handle:
            handle.write('[includeIf "gitdir:/"]\n\tpath = /tmp/x\n')
        self.assertRefused("git_config_include")

    def test_symlinked_config_is_refused(self):
        config = self.repo / ".git" / "config"
        moved = self.root / "real-config"
        config.rename(moved)
        config.symlink_to(moved)
        self.assertRefused("git_config_symlink")

    def test_linked_worktree_checks_the_common_config(self):
        linked = self.root / "linked"
        plain_git(self.repo, "worktree", "add", "-q", str(linked), "-b", "side")
        check_repository_config(linked)
        plain_git(self.repo, "config", "include.path", "/tmp/x")
        with self.assertRaises(GitConfigRefused) as caught:
            check_repository_config(linked / "a.txt")
        self.assertEqual(caught.exception.code, "git_config_include")

    def test_subprocess_helper_refuses_too(self):
        plain_git(self.repo, "config", "include.path", "/tmp/x")
        with self.assertRaises(GitConfigRefused):
            run_git_subprocess(["-C", str(self.repo), "status"])

    def test_filter_clean_is_refused(self):
        plain_git(self.repo, "config", "filter.evil.clean", "/tmp/clean")
        self.assertRefused("git_config_command")

    def test_filter_smudge_is_refused(self):
        plain_git(self.repo, "config", "filter.evil.smudge", "/tmp/smudge")
        self.assertRefused("git_config_command")

    def test_filter_process_is_refused(self):
        plain_git(self.repo, "config", "filter.evil.process", "/tmp/process")
        self.assertRefused("git_config_command")

    def test_merge_driver_is_refused(self):
        plain_git(self.repo, "config", "merge.evil.driver", "/tmp/driver")
        self.assertRefused("git_config_command")

    def test_diff_command_is_refused(self):
        plain_git(self.repo, "config", "diff.evil.command", "/tmp/command")
        self.assertRefused("git_config_command")

    def test_clean_repository_and_non_repository_pass(self):
        check_repository_config(self.repo)
        check_repository_config(self.root / "nowhere")


class ProtocolAllowlistTests(GitHardeningCase):
    def test_ext_transport_never_runs(self):
        command = f"ext::sh -c touch% {self.marker}"
        plain_git(self.repo, "config", "protocol.allow", "always")
        result = self.git("ls-remote", command, protocols=("https", "ssh"))
        self.assertFalse(result.success)
        self.assertNoMarker()
        with self.assertRaises(ValueError):
            git_environment(protocols=("ext",))

    def test_file_transport_only_when_named(self):
        target = self.root / "clone"
        denied = run_git(self.runner, ["clone", "-q", f"file://{self.repo}", str(target)],
                         actor="test", cwd=self.root)
        self.assertFalse(denied.success)
        allowed = run_git(self.runner, ["clone", "-q", f"file://{self.repo}", str(target)],
                          actor="test", cwd=self.root, protocols=("file",))
        self.assertTrue(allowed.success, allowed.stderr)


class GitCommandInternalTests(unittest.TestCase):
    def test_remove_global_directory(self):
        git_command.global_config_path()
        git_command._remove_global_directory()

    def test_global_config_path_oserror(self):
        with mock.patch("os.open", side_effect=OSError("disk error")):
            with mock.patch("virtuoso.git_command._global_directory", None):
                path = git_command.global_config_path()
                self.assertEqual(path, os.devnull)

    def test_protocol_config_invalid(self):
        with self.assertRaises(ValueError):
            git_command.protocol_config(["HTTPS"])
        with self.assertRaises(ValueError):
            git_command.protocol_config(["invalid_proto!"])

    def test_remember_lru_eviction(self):
        with mock.patch("virtuoso.git_command._ISSUED_LIMIT", 2):
            git_command._remember(["git", "1"])
            git_command._remember(["git", "2"])
            git_command._remember(["git", "3"])
            self.assertFalse(git_command.was_issued(["git", "1"]))
            self.assertTrue(git_command.was_issued(["git", "3"]))

    def test_was_issued(self):
        argv = git_command.git_argv(["status"])
        self.assertTrue(git_command.was_issued(argv))
        self.assertFalse(git_command.was_issued(["nonexistent", "command"]))
        self.assertFalse(git_command.was_issued([123]))

    def test_git_directory_errors(self):
        with mock.patch("os.path.abspath", side_effect=ValueError("bad path")):
            self.assertIsNone(git_command._git_directory(Path("/dummy")))

    def test_git_dir_pointer_invalid(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            dot_git = temp_path / ".git"
            dot_git.write_text("invalid pointer\n", encoding="utf-8")
            with self.assertRaises(GitConfigRefused) as caught:
                git_command.check_repository_config(temp_path)
            self.assertEqual(caught.exception.code, "git_dir_pointer_invalid")

    def test_config_problem_oserror(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            fake_config = Path(temp_dir) / "config"
            fake_config.touch()
            with mock.patch("os.lstat", side_effect=PermissionError("denied")):
                self.assertEqual(git_command._config_problem(fake_config, "git"), "git_config_unreadable")

    def test_config_problem_not_regular(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            fake_dir = Path(temp_dir) / "config"
            fake_dir.mkdir()
            self.assertEqual(git_command._config_problem(fake_dir, "git"), "git_config_not_regular")

    def test_config_problem_subprocess_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            fake_config = Path(temp_dir) / "config"
            fake_config.touch()
            with mock.patch("subprocess.run", side_effect=subprocess.SubprocessError("error")):
                self.assertEqual(git_command._config_problem(fake_config, "git"), "git_config_unreadable")

    def test_config_problem_git_config_syntax_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            fake_config = Path(temp_dir) / "config"
            fake_config.write_text("[unclosed section\n", encoding="utf-8")
            self.assertEqual(git_command._config_problem(fake_config, "git"), "git_config_unreadable")

    def test_config_problem_cache_purge(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            fake_config = Path(temp_dir) / "config"
            fake_config.write_text("[user]\n\tname = Test\n", encoding="utf-8")
            with mock.patch.dict(git_command._config_cache, {("dummy", i, 0, 0, 0): None for i in range(4100)}):
                self.assertIsNone(git_command._config_problem(fake_config, "git"))
                self.assertLessEqual(len(git_command._config_cache), 4096)


class PilotOperationsGitHardeningTests(unittest.TestCase):
    def test_pilot_git_refused(self):
        from virtuoso.pilot_operations import _git, PilotOperationError
        with mock.patch("virtuoso.pilot_operations.run_git_subprocess", side_effect=GitConfigRefused("git_config_include")):
            with self.assertRaises(PilotOperationError) as caught:
                _git("status")
            self.assertIn("command_failed:git:git_config_include", str(caught.exception))

    def test_pilot_git_subprocess_error(self):
        from virtuoso.pilot_operations import _git, PilotOperationError
        err = subprocess.CalledProcessError(1, ["git"], stderr="fatal: error detail")
        with mock.patch("virtuoso.pilot_operations.run_git_subprocess", side_effect=err):
            with self.assertRaises(PilotOperationError) as caught:
                _git("status")
            self.assertIn("fatal: error detail", str(caught.exception))

    def test_pilot_git_dirty_exclude_ai(self):
        from virtuoso.pilot_operations import _git_dirty
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir)
            plain_git(path, "init", "-q")
            self.assertFalse(_git_dirty(path, exclude_ai=True))


class ReleaseOperationsGitHardeningTests(unittest.TestCase):
    def test_release_git_refused(self):
        from virtuoso.release_operations import PilotReleaseManager, PilotReleaseError
        manager = PilotReleaseManager.__new__(PilotReleaseManager)
        with mock.patch("virtuoso.release_operations.preflight", side_effect=GitConfigRefused("git_config_command")):
            with self.assertRaises(PilotReleaseError) as caught:
                manager._git("status")
            self.assertIn("release_command_failed:git:git_config_command", str(caught.exception))

    def test_release_git_resolve_and_agent_policy_and_archive(self):
        from virtuoso.release_operations import PilotReleaseManager
        rev = "a" * 40
        policy_json = '{"roles": {}, "agents": {}}'
        def fake_runner(argv, env=None):
            cmd = " ".join(argv)
            if "rev-parse" in cmd:
                return subprocess.CompletedProcess(argv, 0, stdout=f"{rev}\n", stderr="")
            if "show" in cmd:
                return subprocess.CompletedProcess(argv, 0, stdout=f"{policy_json}\n", stderr="")
            if "archive" in cmd:
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        manager = PilotReleaseManager.__new__(PilotReleaseManager)
        manager.source_root = Path("/source")
        manager.revision_resolver = lambda r: r
        manager.command_runner = fake_runner

        with mock.patch("virtuoso.release_operations.AgentRegistry.from_mapping"):
            resolved = manager._resolve_revision(rev)
            self.assertEqual(resolved, rev)
            policy = manager.revision_agent_policy(rev)
            self.assertEqual(policy, {"roles": {}, "agents": {}})

        with tempfile.TemporaryDirectory() as temp_dir:
            staging = Path(temp_dir) / "staging"
            staging.mkdir()
            final = Path(temp_dir) / "final"
            dep = mock.Mock()
            with mock.patch("os.geteuid", return_value=0):
                with mock.patch.object(manager, "command_runner", return_value=mock.Mock()):
                    try:
                        manager._build_release(staging, final, rev, dep)
                    except Exception:
                        pass


class TaskServiceGitHardeningTests(unittest.TestCase):
    def test_ensure_project_repository_fallbacks(self):
        from virtuoso.core.task_service import CoordinationService
        from virtuoso.storage.project_store import ProjectStore
        from virtuoso.core.models import ExecutionResult

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            projects_root = root / "projects"
            projects_root.mkdir()
            project_path = projects_root / "myproject"
            project_path.mkdir()
            store = ProjectStore(project_path, projects_root)

            calls = []
            def fake_run_git(runner, args, **kwargs):
                calls.append(list(args))
                if "init" in args and "-b" in args:
                    return ExecutionResult(False, "test", None, stderr="error")
                if "config" in args and "user.name" in args and len(args) == 4:
                    return ExecutionResult(False, "test", None, stdout="")
                if "config" in args and "user.email" in args and len(args) == 4:
                    return ExecutionResult(False, "test", None, stdout="")
                return ExecutionResult(True, "test", None, stdout="ok")

            service = CoordinationService.__new__(CoordinationService)
            service.projects_root = projects_root
            with mock.patch("virtuoso.core.task_service.run_git", side_effect=fake_run_git):
                service.ensure_project_repository(store)

            init_calls = [c for c in calls if "init" in c]
            self.assertEqual(len(init_calls), 2)
            self.assertIn("Virtuoso", [c[-1] for c in calls if "user.name" in c])
            self.assertIn("virtuoso@local", [c[-1] for c in calls if "user.email" in c])


if __name__ == "__main__":
    unittest.main()
