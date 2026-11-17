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
        plain_git(self.repo, "config", "diff.evil.command", str(script))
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


if __name__ == "__main__":
    unittest.main()
