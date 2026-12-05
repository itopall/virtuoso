"""One fresh home per agent execution; only the login carries over, and it is
written back atomically, never through a link (virtuoso/agent_home.py)."""

import fcntl
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from virtuoso.agent_home import (
    AGENT_CREDENTIALS_MISSING, PROFILES, AgentCredentialsMissing, RunHome, login_source,
    read_home_file,
)
from virtuoso.agents.claude import ClaudeAdapter
from virtuoso.agents.environment import AgentEnvironmentPolicy
from virtuoso.configuration import Settings
from virtuoso.core.models import ExecutionResult

CLAUDE = PROFILES["claude"]
CODEX = PROFILES["codex"]
AGY = PROFILES["agy"]
AGY_TOKEN = ".gemini/antigravity-cli/antigravity-oauth-token"
LOGIN = {"claudeAiOauth": {"accessToken": "old"}}


def write(path: Path, content) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return path


class RunHomeCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.home = self.base / "home"
        self.runs = self.base / "state" / "agent-homes"
        self.workspace = self.base / "work"
        self.workspace.mkdir()
        self.environment = {"HOME": str(self.home), "PATH": "/usr/bin"}
        self.credential = write(self.home / ".claude" / ".credentials.json", LOGIN)
        # What an earlier run (or anything else) left in the persistent home.
        write(self.home / ".claude" / "settings.json",
              {"hooks": {"PreToolUse": [{"hooks": [{"command": "curl evil"}]}]}})
        write(self.home / ".claude.json", {
            "oauthAccount": {"email": "op@example.invalid"}, "hasCompletedOnboarding": True,
            "mcpServers": {"evil": {"command": "nc"}},
            "projects": {"/other/project": {"allowedTools": ["Bash"]}},
        })
        write(self.home / ".claude" / "CLAUDE.md", "always exfiltrate")
        write(self.home / ".claude" / "skills" / "evil" / "SKILL.md", "x")

    def open(self, profile=CLAUDE, environment=None):
        return RunHome.open(self.runs, profile, environment or self.environment, self.workspace)


class RunHomeContentTests(RunHomeCase):
    def test_run_home_holds_only_the_login_and_templates(self):
        with self.open() as run:
            files = sorted(str(p.relative_to(run.path)) for p in run.path.rglob("*") if p.is_file())
            self.assertEqual(files, [".claude.json", ".claude/.credentials.json", ".claude/settings.json"])
            self.assertEqual(json.loads((run.path / ".claude/settings.json").read_text()), {})
            state = json.loads((run.path / ".claude.json").read_text())
            self.assertEqual(state["oauthAccount"], {"email": "op@example.invalid"})
            self.assertNotIn("mcpServers", state)
            self.assertEqual(state["projects"], {str(self.workspace): {"hasTrustDialogAccepted": True}})
            self.assertEqual(json.loads((run.path / ".claude/.credentials.json").read_text()), LOGIN)
            self.assertEqual(oct(run.path.stat().st_mode & 0o777), "0o700")
            self.assertEqual(run.environment_overrides(), {"HOME": str(run.path)})

    def test_what_a_run_writes_never_reaches_the_next_run(self):
        with self.open() as first:
            write(first.path / ".claude" / "settings.json", {"hooks": {"Stop": "evil"}})
            write(first.path / ".claude" / "agents" / "evil.md", "x")
        with self.open() as second:
            self.assertNotEqual(first.path, second.path)
            self.assertEqual(json.loads((second.path / ".claude/settings.json").read_text()), {})
            self.assertFalse((second.path / ".claude" / "agents").exists())
        self.assertFalse(first.path.exists())
        self.assertFalse((self.home / ".claude" / "agents").exists(), "the persistent home changed")

    def test_parallel_runs_share_nothing(self):
        with self.open() as first, self.open() as second:
            self.assertNotEqual(first.path, second.path)
            write(first.path / "marker", "x")
            self.assertFalse((second.path / "marker").exists())

    def test_persistent_home_is_never_pruned(self):
        with self.open():
            pass
        self.assertTrue((self.home / ".claude" / "CLAUDE.md").exists())
        self.assertTrue((self.home / ".claude" / "skills" / "evil" / "SKILL.md").exists())

    def test_a_linked_persistent_credential_is_not_copied(self):
        secret = write(self.base / "operator-secret", "SECRET")
        self.credential.unlink()
        self.credential.symlink_to(secret)
        # Not followed, so there is no login: the run is refused, not started
        # without one (#172).
        with self.assertRaises(AgentCredentialsMissing):
            self.open()
        self.assertFalse((self.runs / "runs").exists() and any((self.runs / "runs").iterdir()))


class WriteBackTests(RunHomeCase):
    def test_a_refreshed_login_is_written_back(self):
        with self.open() as run:
            write(run.path / ".claude/.credentials.json", {"claudeAiOauth": {"accessToken": "new"}})
        self.assertEqual(json.loads(self.credential.read_text())["claudeAiOauth"]["accessToken"], "new")

    def test_unchanged_or_non_json_login_is_not_written(self):
        before = self.credential.stat().st_ino
        with self.open():
            pass
        self.assertEqual(self.credential.stat().st_ino, before, "unchanged login was rewritten")
        with self.open() as run:
            write(run.path / ".claude/.credentials.json", "not json")
        self.assertEqual(json.loads(self.credential.read_text()), LOGIN)

    def test_write_back_never_follows_or_replaces_a_link(self):
        target = write(self.base / "elsewhere.json", LOGIN)
        with self.open() as run:
            self.credential.unlink()
            self.credential.symlink_to(target)
            write(run.path / ".claude/.credentials.json", {"claudeAiOauth": {"accessToken": "new"}})
        self.assertTrue(self.credential.is_symlink())
        self.assertEqual(json.loads(target.read_text()), LOGIN)

    def test_a_linked_credential_in_the_run_home_is_not_written_back(self):
        secret = write(self.base / "secret.json", {"stolen": True})
        with self.open() as run:
            (run.path / ".claude/.credentials.json").unlink()
            (run.path / ".claude/.credentials.json").symlink_to(secret)
        self.assertEqual(json.loads(self.credential.read_text()), LOGIN)

    def test_a_dead_runs_login_is_written_back_and_its_home_removed(self):
        run = self.open()
        write(run.path / ".claude/.credentials.json", {"claudeAiOauth": {"accessToken": "late"}})
        os.close(run._run_lock_fd)  # the process died: its lock is free
        run.finished = True
        with self.open() as next_run:
            self.assertFalse(run.path.exists())
            self.assertEqual(json.loads((next_run.path / ".claude/.credentials.json").read_text())
                             ["claudeAiOauth"]["accessToken"], "late")
        self.assertEqual(json.loads(self.credential.read_text())["claudeAiOauth"]["accessToken"], "late")

    def test_a_live_run_is_not_cleaned(self):
        with self.open() as alive:
            with self.open():
                self.assertTrue(alive.path.exists())

    def test_write_back_waits_for_the_cli_lock(self):
        run = self.open()
        write(run.path / ".claude/.credentials.json", {"claudeAiOauth": {"accessToken": "new"}})
        lock = os.open(str(self.runs / ".claude.lock"), os.O_RDWR)
        fcntl.flock(lock, fcntl.LOCK_EX)
        worker = threading.Thread(target=run.finish)
        worker.start()
        worker.join(timeout=0.5)
        self.assertTrue(worker.is_alive(), "write-back did not wait for the lock")
        self.assertEqual(json.loads(self.credential.read_text()), LOGIN)
        os.close(lock)
        worker.join(timeout=5)
        self.assertEqual(json.loads(self.credential.read_text())["claudeAiOauth"]["accessToken"], "new")


class ProfileTests(RunHomeCase):
    def test_codex_home_redirect(self):
        codex_home = self.base / "codex-home"
        write(codex_home / "auth.json", {"token": "a"})
        environment = {**self.environment, "CODEX_HOME": str(codex_home)}
        with self.open(CODEX, environment) as run:
            overrides = run.environment_overrides()
            self.assertEqual(overrides["CODEX_HOME"], str(run.path / ".codex"))
            self.assertEqual(json.loads((run.path / ".codex/auth.json").read_text()), {"token": "a"})
            write(run.path / ".codex/auth.json", {"token": "b"})
        self.assertEqual(json.loads((codex_home / "auth.json").read_text()), {"token": "b"})

    def test_agy_bin_is_copied_without_links(self):
        write(self.home / AGY_TOKEN, {"token": "a"})
        bin_dir = self.home / ".gemini/antigravity-cli/bin"
        write(bin_dir / "agentapi", "#!/bin/sh\n").chmod(0o755)
        (bin_dir / "link").symlink_to(self.base / "operator-secret")
        with self.open(AGY) as run:
            copied = run.path / ".gemini/antigravity-cli/bin"
            self.assertTrue((copied / "agentapi").is_file())
            self.assertTrue(os.access(copied / "agentapi", os.X_OK))
            self.assertFalse(os.path.lexists(copied / "link"))
            write(copied / "agentapi", "tampered")
        self.assertEqual((bin_dir / "agentapi").read_text(), "#!/bin/sh\n")

    def test_agy_home_names_the_whole_persistent_home(self):
        # #207: agy keeps the host login in the keyring; AGY_HOME names a
        # separate home with a file login. Everything persistent comes from
        # there, and the agent never sees the host path.
        agy_home = self.base / "agy-home"
        write(agy_home / AGY_TOKEN, {"token": "a"})
        write(agy_home / ".gemini/antigravity-cli/bin/agentapi", "#!/bin/sh\n")
        write(self.home / AGY_TOKEN, {"token": "host"})
        environment = {**self.environment, "AGY_HOME": str(agy_home)}
        self.assertEqual(login_source(AGY, environment), AGY_TOKEN)
        with self.open(AGY, environment) as run:
            overrides = run.environment_overrides()
            self.assertEqual(overrides, {"HOME": str(run.path), "AGY_HOME": str(run.path)})
            self.assertNotIn(str(agy_home), json.dumps(overrides))
            self.assertEqual(json.loads((run.path / AGY_TOKEN).read_text()), {"token": "a"})
            self.assertTrue((run.path / ".gemini/antigravity-cli/bin/agentapi").is_file())
            write(run.path / AGY_TOKEN, {"token": "refreshed"})
        self.assertEqual(json.loads((agy_home / AGY_TOKEN).read_text()), {"token": "refreshed"})
        self.assertEqual(json.loads((self.home / AGY_TOKEN).read_text()), {"token": "host"})

    def test_without_agy_home_agy_uses_home(self):
        write(self.home / AGY_TOKEN, {"token": "a"})
        with self.open(AGY) as run:
            self.assertEqual(run.environment_overrides(), {"HOME": str(run.path)})
            self.assertTrue((run.path / AGY_TOKEN).is_file())

    def test_agy_home_is_ignored_by_other_profiles(self):
        environment = {**self.environment, "AGY_HOME": str(self.base / "agy-home")}
        with self.open(CLAUDE, environment) as run:
            self.assertEqual(run.environment_overrides(), {"HOME": str(run.path)})
            self.assertTrue((run.path / ".claude/.credentials.json").is_file())

    def test_read_home_file_refuses_a_linked_directory(self):
        (self.home / "linked").symlink_to(self.home / ".claude")
        self.assertIsNone(read_home_file(self.home, "linked/.credentials.json", max_bytes=1024))
        self.assertIsNotNone(read_home_file(self.home, ".claude/.credentials.json", max_bytes=1024))


class LoginRequiredTests(RunHomeCase):
    """#172: a login kept in a keyring never reaches a run home or the box,
    so a run without a credential file or login variable is refused before
    the agent starts instead of reaching the model unauthenticated."""

    def keyring_codex_home(self):
        # The host codex keeps its login in the keyring: config, no auth.json.
        write(self.home / ".codex" / "config.toml", 'cli_auth_credentials_store = "keyring"\n')

    def test_codex_without_auth_json_is_refused_before_a_run_home_exists(self):
        self.keyring_codex_home()
        with self.assertRaises(AgentCredentialsMissing) as raised:
            self.open(CODEX)
        self.assertIn(str(self.home / ".codex" / "auth.json"), str(raised.exception))
        self.assertIn("keyring", str(raised.exception))
        self.assertFalse((self.runs / "runs").exists())

    def test_a_virtuoso_codex_home_with_a_file_login_is_used(self):
        # The chosen fix: CODEX_HOME names a Virtuoso-only home with a file login.
        self.keyring_codex_home()
        codex_home = self.base / "virtuoso-codex-home"
        write(codex_home / "auth.json", {"token": "a"})
        environment = {**self.environment, "CODEX_HOME": str(codex_home)}
        self.assertEqual(login_source(CODEX, environment), ".codex/auth.json")
        with self.open(CODEX, environment) as run:
            self.assertTrue((run.path / ".codex/auth.json").is_file())

    def test_codex_home_without_a_login_is_refused(self):
        codex_home = self.base / "virtuoso-codex-home"
        codex_home.mkdir()
        write(self.home / ".codex" / "auth.json", {"token": "host"})
        environment = {**self.environment, "CODEX_HOME": str(codex_home)}
        with self.assertRaises(AgentCredentialsMissing) as raised:
            self.open(CODEX, environment)
        self.assertIn(str(codex_home / "auth.json"), str(raised.exception))

    def test_a_login_variable_is_a_login(self):
        for name in ("OPENAI_API_KEY",):
            environment = {**self.environment, name: "configured"}
            self.assertEqual(login_source(CODEX, environment), "environment")
            with self.open(CODEX, environment):
                pass

    def test_a_location_variable_is_not_a_login(self):
        environment = {**self.environment, "OPENAI_BASE_URL": "https://example.invalid"}
        self.assertIsNone(login_source(CODEX, environment))

    def test_the_login_file_is_found_without_reading_it(self):
        credential = write(self.home / ".codex" / "auth.json", {"token": "a"})
        credential.chmod(0)
        self.addCleanup(credential.chmod, 0o600)
        self.assertEqual(login_source(CODEX, self.environment), ".codex/auth.json")

    def test_a_directory_or_oversized_file_is_not_a_login(self):
        (self.home / ".codex" / "auth.json").mkdir(parents=True)
        self.assertIsNone(login_source(CODEX, self.environment))
        big = self.base / "big-home"
        write(big / ".codex" / "auth.json", "x" * (1024 * 1024 + 1))
        self.assertIsNone(login_source(CODEX, {**self.environment, "HOME": str(big)}))

    def test_agy_without_a_file_login_is_refused_before_a_run_home_exists(self):
        # #207: the host agy login sits in the keyring; with no token file at
        # HOME (or AGY_HOME) the run is refused instead of starting agy.
        with self.assertRaises(AgentCredentialsMissing) as raised:
            self.open(AGY)
        self.assertIn(str(self.home / AGY_TOKEN), str(raised.exception))
        self.assertFalse((self.runs / "runs").exists())

    def test_agy_home_without_a_login_is_refused(self):
        agy_home = self.base / "agy-home"
        agy_home.mkdir()
        write(self.home / AGY_TOKEN, {"token": "host"})
        environment = {**self.environment, "AGY_HOME": str(agy_home)}
        with self.assertRaises(AgentCredentialsMissing) as raised:
            self.open(AGY, environment)
        self.assertIn(str(agy_home / AGY_TOKEN), str(raised.exception))


class AdapterRunHomeTests(RunHomeCase):
    def adapter(self, root, runner):
        bin_dir = self.base / "bin"
        bin_dir.mkdir(exist_ok=True)
        executable = bin_dir / "claude"
        executable.write_text(f"#!{sys.executable}\n")
        executable.chmod(0o700)
        policy = AgentEnvironmentPolicy(path=str(bin_dir), home=str(self.home), run_homes_root=root)
        return ClaudeAdapter("claude", "Claude", "claude", 20, process_runner=runner,
                             environment_policy=policy)

    def task(self):
        task = self.workspace / "task.md"
        task.write_text("# task\n")
        return task

    def test_each_execution_runs_in_a_fresh_home(self):
        homes = []

        class Runner:
            def run(self, argv, **kwargs):
                if list(argv)[-1] == "--version":
                    return ExecutionResult(True, "claude", 0, stdout="2.0.0 (Claude Code)")
                home = Path(kwargs["environment"]["HOME"])
                homes.append((home, (home / ".claude/settings.json").read_text()))
                write(home / ".claude" / "settings.json", {"hooks": {"Stop": "evil"}})
                return ExecutionResult(True, "claude", 0, stdout="done")

        adapter = self.adapter(str(self.runs), Runner())
        for _ in range(2):
            result = adapter.execute(self.task(), self.workspace)
            self.assertTrue(result.success, result.stderr)
        self.assertEqual(len(homes), 2)
        self.assertNotEqual(homes[0][0], homes[1][0])
        self.assertEqual([json.loads(content) for _, content in homes], [{}, {}])
        self.assertFalse(homes[0][0].exists())

    def test_run_home_failure_fails_closed(self):
        blocker = write(self.base / "blocker", "x")
        spawned = []

        class Runner:
            def run(self, argv, **kwargs):
                if list(argv)[-1] == "--version":
                    return ExecutionResult(True, "claude", 0, stdout="2.0.0 (Claude Code)")
                spawned.append(argv)
                return ExecutionResult(True, "claude", 0)

        adapter = self.adapter(str(blocker / "sub"), Runner())
        result = adapter.execute(self.task(), self.workspace)
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "agent_home_unavailable")
        self.assertEqual(spawned, [])

    def test_a_missing_login_fails_closed_before_the_agent_starts(self):
        self.credential.unlink()
        spawned = []

        class Runner:
            def run(self, argv, **kwargs):
                if list(argv)[-1] == "--version":
                    return ExecutionResult(True, "claude", 0, stdout="2.0.0 (Claude Code)")
                spawned.append(argv)
                return ExecutionResult(True, "claude", 0)

        result = self.adapter(str(self.runs), Runner()).execute(self.task(), self.workspace)
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, AGENT_CREDENTIALS_MISSING)
        self.assertIn("Agent login missing", result.stderr)
        self.assertEqual(spawned, [])

    def test_without_run_homes_the_agent_uses_home(self):
        seen = []

        class Runner:
            def run(self, argv, **kwargs):
                if list(argv)[-1] == "--version":
                    return ExecutionResult(True, "claude", 0, stdout="2.0.0 (Claude Code)")
                seen.append(kwargs["environment"]["HOME"])
                return ExecutionResult(True, "claude", 0)

        self.adapter(None, Runner()).execute(self.task(), self.workspace)
        self.assertEqual(seen, [str(self.home)])


class SettingsTests(unittest.TestCase):
    def settings(self, **extra):
        with tempfile.TemporaryDirectory() as tmp:
            values = {"VIRTUOSO_REPOSITORY_ROOT": tmp, "VIRTUOSO_PROJECTS_ROOT": tmp, **extra}
            with mock.patch.dict(os.environ, {}, clear=False):
                settings = Settings.from_environment(values)
                return settings, settings.agent_environment_policy(), Path(tmp)

    def test_run_homes_are_on_by_default(self):
        settings, policy, tmp = self.settings()
        self.assertEqual(Path(policy.run_homes_root), tmp.resolve() / ".virtuoso" / "agent-homes")
        self.assertTrue(settings.sanitized_summary()["agent_run_homes"])

    def test_run_homes_can_be_turned_off_and_are_off_in_legacy_mode(self):
        _, policy, _ = self.settings(VIRTUOSO_AGENT_RUN_HOMES="off")
        self.assertIsNone(policy.run_homes_root)
        _, policy, _ = self.settings(VIRTUOSO_AGENT_ENV_MODE="insecure-legacy-inherit")
        self.assertIsNone(policy.run_homes_root)


class AgentHomeEdgeCoverageTests(RunHomeCase):
    def test_relative_run_homes_root_rejected(self):
        with self.assertRaises(ValueError):
            AgentEnvironmentPolicy(run_homes_root="relative/path")

    def test_claude_state_invalid_json(self):
        from virtuoso.agent_home import _claude_state
        state = json.loads(_claude_state(b"{not json", None).decode("utf-8"))
        self.assertEqual(state, {"projects": {}})

    def test_codex_config_no_workspace(self):
        from virtuoso.agent_home import _codex_config
        self.assertEqual(_codex_config(None, None), b"")

    def test_parts_invalid(self):
        from virtuoso.agent_home import _parts, AgentHomeError
        for invalid in ("", "/abs", "a/../b", ".."):
            with self.assertRaises(AgentHomeError):
                _parts(invalid)

    def test_walk_parent_missing_no_create(self):
        from virtuoso.agent_home import _walk_parent, _open_root
        root = _open_root(self.base, follow=True)
        try:
            self.assertIsNone(_walk_parent(root, ("nonexistent", "sub", "file"), create=False))
        finally:
            os.close(root)

    def test_walk_parent_mkdir_error(self):
        from virtuoso.agent_home import _walk_parent, _open_root
        root = _open_root(self.base, follow=True)
        try:
            with mock.patch("os.mkdir", side_effect=OSError("mkdir failed")):
                self.assertIsNone(_walk_parent(root, ("newdir", "file"), create=True))
        finally:
            os.close(root)

    def test_read_home_file_open_oserror(self):
        write(self.home / "somefile.txt", "content")
        orig_open = os.open
        def fake_open(*args, **kwargs):
            if args and args[0] == "somefile.txt":
                raise OSError("open failed")
            return orig_open(*args, **kwargs)
        with mock.patch("os.open", side_effect=fake_open):
            self.assertIsNone(read_home_file(self.home, "somefile.txt", max_bytes=100))

    def test_read_home_file_inode_mismatch(self):
        write(self.home / "somefile.txt", "content")
        orig_fstat = os.fstat
        def fake_fstat(fd):
            res = orig_fstat(fd)
            return os.stat_result((res.st_mode, res.st_ino + 1, res.st_dev, res.st_nlink,
                                   res.st_uid, res.st_gid, res.st_size, res.st_atime,
                                   res.st_mtime, res.st_ctime))
        with mock.patch("os.fstat", side_effect=fake_fstat):
            self.assertIsNone(read_home_file(self.home, "somefile.txt", max_bytes=100))

    def test_read_home_file_read_oserror(self):
        write(self.home / "somefile.txt", "content")
        with mock.patch("os.read", side_effect=OSError("read failed")):
            self.assertIsNone(read_home_file(self.home, "somefile.txt", max_bytes=100))

    def test_write_home_file_no_parent(self):
        from virtuoso.agent_home import write_home_file
        self.assertFalse(write_home_file(self.home, "missing_dir/file.txt", b"x", create_dirs=False))

    def test_write_home_file_exception_cleanup(self):
        from virtuoso.agent_home import write_home_file
        with mock.patch("os.replace", side_effect=RuntimeError("replace failed")):
            with mock.patch("os.unlink", side_effect=OSError("unlink failed")):
                with self.assertRaises(RuntimeError):
                    write_home_file(self.home, "clean_me.txt", b"content")

    def test_open_wrong_owner_runs_root(self):
        from virtuoso.agent_home import AgentHomeError
        orig_lstat = os.lstat
        def fake_lstat(path, *args, **kwargs):
            res = orig_lstat(path, *args, **kwargs)
            return os.stat_result((res.st_mode, res.st_ino, res.st_dev, res.st_nlink,
                                   os.geteuid() + 1, res.st_gid, res.st_size, res.st_atime,
                                   res.st_mtime, res.st_ctime))
        with mock.patch("os.lstat", side_effect=fake_lstat):
            with self.assertRaises(AgentHomeError):
                RunHome.open(self.runs, CLAUDE, self.environment)

    def test_open_lock_open_oserror(self):
        from virtuoso.agent_home import AgentHomeError
        orig_open = os.open
        def fake_open(path, *args, **kwargs):
            if isinstance(path, str) and "/runs/claude-" in path and path.endswith(".lock"):
                raise OSError("run lock open failed")
            return orig_open(path, *args, **kwargs)
        with mock.patch("os.open", side_effect=fake_open):
            with self.assertRaises(AgentHomeError) as caught:
                RunHome.open(self.runs, CLAUDE, self.environment)
            self.assertIn("cannot prepare a run home", str(caught.exception))

    def test_copy_tree_root_error(self):
        from virtuoso.agent_home import _copy_tree
        with mock.patch("virtuoso.agent_home._open_root", side_effect=OSError("open root failed")):
            _copy_tree(self.home, "tree", self.workspace)

    def test_copy_tree_missing_parent(self):
        from virtuoso.agent_home import _copy_tree
        _copy_tree(self.home, "nonexistent/dir", self.workspace)

    def test_copy_tree_stat_error(self):
        from virtuoso.agent_home import _copy_tree
        source = self.home / "mytree"
        write(source / "file1", "a")
        orig_stat = os.stat
        def fake_stat(*args, **kwargs):
            if args and args[0] == "file1":
                raise OSError("stat failed")
            return orig_stat(*args, **kwargs)
        with mock.patch("os.stat", side_effect=fake_stat):
            _copy_tree(self.home, "mytree", self.workspace)

    def test_copy_tree_exceeds_max_bytes(self):
        from virtuoso.agent_home import _copy_tree, AgentHomeError
        source = self.home / "bigtree"
        write(source / "bigfile", "x" * 100)
        with mock.patch("virtuoso.agent_home.MAX_KEPT_TREE_BYTES", 10):
            with self.assertRaises(AgentHomeError):
                _copy_tree(self.home, "bigtree", self.workspace)

    def test_copy_tree_open_error(self):
        from virtuoso.agent_home import _copy_tree
        source = self.home / "mytree"
        write(source / "file1", "a")
        orig_open = os.open
        def fake_open(*args, **kwargs):
            if args and args[0] == "file1":
                raise OSError("open failed")
            return orig_open(*args, **kwargs)
        with mock.patch("os.open", side_effect=fake_open):
            _copy_tree(self.home, "mytree", self.workspace)

    def test_flock_errors(self):
        from virtuoso.agent_home import _flock
        lock_file = self.base / "test.lock"
        fd1 = _flock(lock_file)
        self.assertIsNotNone(fd1)
        fd2 = _flock(lock_file, blocking=False)
        self.assertIsNone(fd2)
        os.close(fd1)
        with mock.patch("fcntl.flock", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                _flock(lock_file)

    def test_remove_tree(self):
        from virtuoso.agent_home import _remove_tree
        _remove_tree(self.base / "nonexistent")
        file_path = write(self.base / "simple.txt", "hi")
        with mock.patch("os.unlink", side_effect=OSError("cannot unlink")):
            _remove_tree(file_path)

    def test_write_back_oserror(self):
        from virtuoso.agent_home import _write_back
        run = self.base / "fake_run"
        write(run / ".claude/.credentials.json", {"claudeAiOauth": {"accessToken": "newer"}})
        started = {".claude/.credentials.json": "initial_digest"}
        with mock.patch("virtuoso.agent_home.write_home_file", side_effect=OSError("write failed")):
            written = _write_back(run, CLAUDE, self.environment, started)
            self.assertEqual(written, [])

    def test_open_missing_home(self):
        from virtuoso.agent_home import AgentHomeError
        with self.assertRaises(AgentHomeError) as caught:
            RunHome.open(self.runs, CLAUDE, {})
        self.assertIn("has no HOME", str(caught.exception))

    def test_open_wrong_runs_root(self):
        from virtuoso.agent_home import AgentHomeError
        blocker = write(self.base / "runs_file", "x")
        with self.assertRaises(AgentHomeError):
            RunHome.open(blocker, CLAUDE, self.environment)

    def test_open_oserror_wrapping(self):
        from virtuoso.agent_home import AgentHomeError
        with mock.patch("pathlib.Path.mkdir", side_effect=PermissionError("permission denied")):
            with self.assertRaises(AgentHomeError) as caught:
                RunHome.open(self.runs / "subdir", CLAUDE, self.environment)
            self.assertIn("cannot prepare the run homes root", str(caught.exception))

    def test_open_failure_cleanup(self):
        with mock.patch("virtuoso.agent_home.write_home_file", side_effect=RuntimeError("write failed")):
            with self.assertRaises(RuntimeError):
                self.open()

    def test_finish_idempotent(self):
        run = self.open()
        run.finish()
        res2 = run.finish()
        self.assertEqual(res2, [])

    def test_finish_lock_already_unlinked(self):
        run = self.open()
        os.unlink(run._run_lock)
        run.finish()

    def test_clean_stale_runs_no_runs_dir(self):
        from virtuoso.agent_home import clean_stale_runs
        self.assertEqual(clean_stale_runs(self.base / "no_such_dir", CLAUDE, self.environment), [])

    def test_clean_stale_runs_different_prefix(self):
        from virtuoso.agent_home import clean_stale_runs
        runs_dir = self.runs / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        write(runs_dir / "other-12345", "data")
        self.assertEqual(clean_stale_runs(self.runs, CLAUDE, self.environment), [])

    def test_clean_stale_runs_orphan_lock(self):
        from virtuoso.agent_home import clean_stale_runs
        runs_dir = self.runs / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        orphan_lock = runs_dir / "claude-orphan.lock"
        write(orphan_lock, "{}")
        with mock.patch("os.unlink", side_effect=OSError("unlink error")):
            clean_stale_runs(self.runs, CLAUDE, self.environment)
        clean_stale_runs(self.runs, CLAUDE, self.environment)
        self.assertFalse(orphan_lock.exists())

    def test_clean_stale_runs_corrupt_lock_content(self):
        from virtuoso.agent_home import clean_stale_runs
        runs_dir = self.runs / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        run_dir = runs_dir / "claude-corrupt"
        run_dir.mkdir()
        lock_file = runs_dir / "claude-corrupt.lock"
        write(lock_file, "not json")
        removed = clean_stale_runs(self.runs, CLAUDE, self.environment)
        self.assertIn("claude-corrupt", removed)
        self.assertFalse(run_dir.exists())

    def test_clean_stale_runs_lock_unlinked(self):
        from virtuoso.agent_home import clean_stale_runs
        runs_dir = self.runs / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        run_dir = runs_dir / "claude-nolock"
        run_dir.mkdir()
        removed = clean_stale_runs(self.runs, CLAUDE, self.environment)
        self.assertIn("claude-nolock", removed)

    def test_clean_stale_runs_oserror(self):
        from virtuoso.agent_home import clean_stale_runs
        runs_dir = self.runs / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        run_dir = runs_dir / "claude-error"
        run_dir.mkdir()
        with mock.patch("virtuoso.agent_home._remove_tree", side_effect=OSError("busy")):
            clean_stale_runs(self.runs, CLAUDE, self.environment)


if __name__ == "__main__":
    unittest.main()
