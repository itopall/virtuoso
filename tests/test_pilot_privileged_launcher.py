import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.render_pilot_release_trust import render


ROOT = Path(__file__).resolve().parents[1]


def load_launcher():
    loader = importlib.machinery.SourceFileLoader(
        "virtuoso_privileged_launcher", str(ROOT / "deploy" / "virtuoso-pilot")
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    loader.exec_module(module)
    return module


def git(*arguments):
    return subprocess.run(
        ["git", *map(str, arguments)], check=True, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


class PrivilegedPilotLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        git("init", "-b", "main", self.source)
        git("-C", self.source, "config", "user.email", "pilot@example.invalid")
        git("-C", self.source, "config", "user.name", "Pilot Test")
        (self.source / "scripts").mkdir()
        (self.source / "scripts" / "virtuoso_pilot.py").write_text(
            "import json, sys\nprint(json.dumps(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        (self.source / "tracked.txt").write_text("trusted\n", encoding="utf-8")
        git("-C", self.source, "add", ".")
        git("-C", self.source, "commit", "-m", "trusted release")
        self.revision = git("-C", self.source, "rev-parse", "HEAD").stdout.strip()
        self.policy = self.root / "release-trust.json"
        self.policy.write_text(
            json.dumps(render(self.source, self.revision), sort_keys=True),
            encoding="utf-8",
        )
        self.policy.chmod(0o600)
        self.launcher = load_launcher()

    def tearDown(self):
        self.temporary.cleanup()

    def record(self):
        return self.launcher.load_trust_record(
            self.revision, policy_path=self.policy, expected_uid=os.getuid()
        )

    def test_argument_grammar_rejects_privileged_path_and_command_injection(self):
        accepted = self.launcher.parse_invocation(
            ["--json", "deploy", self.revision, "--plan"]
        )
        self.assertTrue(accepted.plan)
        self.assertTrue(accepted.json_output)
        for arguments in (
            ["deploy", self.revision[:12]],
            ["deploy", self.revision, "--source", str(self.source)],
            ["--config-dir", str(self.root), "deploy", self.revision],
            ["systemctl", "stop", "ssh.service"],
            ["deploy", self.revision, "--plan", "--approve-config-migration"],
            ["deploy", self.revision, "--plan", "--plan"],
        ):
            with self.subTest(arguments=arguments):
                with self.assertRaises(self.launcher.LauncherError):
                    self.launcher.parse_invocation(arguments)

    def test_snapshot_uses_trusted_commit_and_excludes_dirty_worktree(self):
        (self.source / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        (self.source / "untracked-root-code.py").write_text(
            "raise SystemExit('untrusted')\n", encoding="utf-8"
        )
        with tempfile.TemporaryDirectory(dir=self.root) as temporary:
            snapshot = self.launcher.build_trusted_snapshot(
                self.record(), Path(temporary)
            )
            self.assertEqual(
                (snapshot / "tracked.txt").read_text(encoding="utf-8"), "trusted\n"
            )
            self.assertFalse((snapshot / "untracked-root-code.py").exists())
            self.assertEqual(
                self.launcher._git(snapshot, "rev-parse", "HEAD").stdout.strip(),
                self.revision,
            )
            self.assertEqual(
                self.launcher._git(snapshot, "status", "--short").stdout, ""
            )

    def test_unlisted_revision_and_mutable_or_symlink_policy_fail_closed(self):
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "deployment_revision_not_trusted"
        ):
            self.launcher.load_trust_record(
                "f" * 40, policy_path=self.policy, expected_uid=os.getuid()
            )
        self.policy.chmod(0o622)
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "release_trust_policy_not_root_controlled"
        ):
            self.record()
        self.policy.chmod(0o600)
        link = self.root / "policy-link.json"
        link.symlink_to(self.policy)
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "release_trust_policy_unavailable"
        ):
            self.launcher.load_trust_record(
                self.revision, policy_path=link, expected_uid=os.getuid()
            )

    def test_archive_digest_tampering_is_rejected(self):
        payload = json.loads(self.policy.read_text(encoding="utf-8"))
        payload["revisions"][self.revision]["archive_sha256"] = "0" * 64
        self.policy.write_text(json.dumps(payload), encoding="utf-8")
        with tempfile.TemporaryDirectory(dir=self.root) as temporary:
            with self.assertRaisesRegex(
                self.launcher.LauncherError, "trusted_release_archive_digest_mismatch"
            ):
                self.launcher.build_trusted_snapshot(
                    self.record(), Path(temporary)
                )

    def test_bootstrap_executes_only_verified_snapshot_entrypoint(self):
        marker = self.root / "bootstrap-argv.json"
        script = self.source / "scripts" / "virtuoso_pilot.py"
        script.write_text(
            "import json, sys\n"
            f"open({str(marker)!r}, 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        git("-C", self.source, "add", str(script.relative_to(self.source)))
        git("-C", self.source, "commit", "-m", "bootstrap entrypoint")
        revision = git("-C", self.source, "rev-parse", "HEAD").stdout.strip()
        self.policy.write_text(
            json.dumps(render(self.source, revision), sort_keys=True), encoding="utf-8"
        )
        record = self.launcher.load_trust_record(
            revision, policy_path=self.policy, expected_uid=os.getuid()
        )
        self.launcher._safe_active_runtime = lambda: (Path(sys.executable), None)
        with tempfile.TemporaryDirectory(dir=self.root) as temporary:
            snapshot = self.launcher.build_trusted_snapshot(record, Path(temporary))
            result = self.launcher.execute(
                self.launcher.Invocation(revision, plan=True), snapshot
            )
            self.assertEqual(result, 0)
            arguments = json.loads(marker.read_text(encoding="utf-8"))
            self.assertEqual(arguments[0:2], ["--source", str(snapshot)])
            self.assertEqual(arguments[2:], ["deploy", revision, "--plan"])

    def test_launcher_has_no_shell_or_environment_override_boundary(self):
        source = (ROOT / "deploy" / "virtuoso-pilot").read_text(encoding="utf-8")
        self.assertNotIn("shell=True", source)
        self.assertNotIn("os.system", source)
        self.assertNotIn("os.environ.get", source)
        self.assertNotIn("/home/", source)
        self.assertIn("shell=False", source)


if __name__ == "__main__":
    unittest.main()
