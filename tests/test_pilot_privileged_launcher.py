import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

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
        self.archives = self.root / "trusted-archives"
        self.archives.mkdir(mode=0o700)
        self.archive = self.archives / f"{self.revision}.tar"
        self.policy = self.root / "release-trust.json"
        self.policy.write_text(
            json.dumps(render(self.source, self.revision, self.archive), sort_keys=True),
            encoding="utf-8",
        )
        self.policy.chmod(0o600)
        self.launcher = load_launcher()
        # The managed test sandbox maps host-root filesystem ownership to nobody.
        self.launcher.ROOT_OWNER_UID = os.stat("/").st_uid

    def tearDown(self):
        self.temporary.cleanup()

    def record(self, revision=None):
        return self.launcher.load_trust_record(
            revision or self.revision,
            policy_path=self.policy,
            expected_uid=os.getuid(),
        )

    def snapshot(self, record=None):
        temporary = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(temporary.cleanup)
        workspace = Path(temporary.name)
        return self.launcher.build_trusted_snapshot(
            record or self.record(), workspace,
            archives_root=self.archives, expected_uid=os.getuid(),
        )

    def test_argument_grammar_rejects_every_privileged_override(self):
        accepted = self.launcher.parse_invocation(
            ["--json", "deploy", self.revision, "--plan"]
        )
        self.assertTrue(accepted.plan)
        self.assertTrue(accepted.json_output)
        rejected = (
            [], ["--help", "deploy", self.revision],
            ["deploy", self.revision[:12]],
            ["deploy", self.revision.upper()], ["deploy", "g" * 40],
            ["deploy", self.revision, "--source", str(self.source)],
            ["--source", str(self.source), "deploy", self.revision],
            ["--config-dir", str(self.root), "deploy", self.revision],
            ["--env-file", str(self.root / "evil"), "deploy", self.revision],
            ["--principal", "root", "deploy", self.revision],
            ["systemctl", "stop", "ssh.service"],
            ["python3", str(self.source / "evil.py")],
            ["deploy", self.revision, "--plan", "--approve-config-migration"],
            ["deploy", self.revision, "--plan", "--plan"],
            ["--", "deploy", self.revision],
        )
        for arguments in rejected:
            with self.subTest(arguments=arguments):
                with self.assertRaises(self.launcher.LauncherError):
                    self.launcher.parse_invocation(arguments)

    def test_static_archive_excludes_dirty_and_replaced_worktree(self):
        (self.source / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        (self.source / "untracked-root-code.py").write_text(
            "raise SystemExit('untrusted')\n", encoding="utf-8"
        )
        original = self.root / "replaced-source"
        self.source.rename(original)
        malicious = self.root / "malicious"
        malicious.mkdir()
        (malicious / "root.py").write_text("raise SystemExit('owned')\n")
        self.source.symlink_to(malicious, target_is_directory=True)
        snapshot = self.snapshot()
        self.assertEqual(
            (snapshot / "tracked.txt").read_text(encoding="utf-8"), "trusted\n"
        )
        self.assertFalse((snapshot / "untracked-root-code.py").exists())
        self.assertFalse((snapshot / "root.py").exists())
        self.assertEqual(
            self.launcher._git(snapshot, "rev-parse", "HEAD").stdout.strip(),
            self.revision,
        )
        self.assertEqual(self.launcher._git(snapshot, "status", "--short").stdout, "")

    def test_user_git_config_and_object_database_are_never_opened_by_root_boundary(self):
        git(
            "-C", self.source, "config", "remote.evil.url",
            "ext::sh -c 'touch should-not-run'",
        )
        git("-C", self.source, "config", "remote.evil.promisor", "true")
        git("-C", self.source, "config", "extensions.partialClone", "evil")
        object_directory = self.source / ".git" / "objects"
        object_directory.rename(self.source / ".git" / "objects.replaced")
        object_directory.mkdir()
        calls = []
        original_git = self.launcher._git

        def recording_git(path, *arguments, **kwargs):
            calls.append(Path(path))
            return original_git(path, *arguments, **kwargs)

        self.launcher._git = recording_git
        snapshot = self.snapshot()
        self.assertTrue(calls)
        self.assertTrue(all(path == snapshot for path in calls))

    def test_unlisted_revision_and_bad_revision_records_fail_closed(self):
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "deployment_revision_not_trusted"
        ):
            self.record("f" * 40)
        payload = json.loads(self.policy.read_text(encoding="utf-8"))
        payload["revisions"][self.revision]["commit_base64"] = "not base64!"
        self.policy.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "trusted_release_commit_encoding_invalid"
        ):
            self.snapshot(self.record())

    def test_mutable_wrong_owner_and_symlink_trust_policy_fail_closed(self):
        self.policy.chmod(0o622)
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "release_trust_policy_not_root_controlled"
        ):
            self.record()
        self.policy.chmod(0o600)
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "release_trust_policy_not_root_controlled"
        ):
            self.launcher.load_trust_record(
                self.revision, policy_path=self.policy, expected_uid=os.getuid() + 1
            )
        link = self.root / "policy-link.json"
        link.symlink_to(self.policy)
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "release_trust_policy_unavailable"
        ):
            self.launcher.load_trust_record(
                self.revision, policy_path=link, expected_uid=os.getuid()
            )

    def test_archive_digest_mutability_and_symlink_fail_closed(self):
        self.archive.write_bytes(self.archive.read_bytes() + b"tamper")
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "trusted_release_archive_digest_mismatch"
        ):
            self.snapshot()
        self.archive.unlink()
        alternate = self.root / "alternate.tar"
        alternate.write_bytes(b"not a tar")
        self.archive.symlink_to(alternate)
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "trusted_release_archive_unavailable"
        ):
            self.snapshot()

    def test_mutable_or_wrong_owner_archive_fails_before_parsing(self):
        self.archive.chmod(0o622)
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "trusted_release_archive_not_root_controlled"
        ):
            self.snapshot()
        self.archive.chmod(0o600)
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "trusted_release_archive_not_root_controlled"
        ):
            with tempfile.TemporaryDirectory(dir=self.root) as temporary:
                self.launcher.build_trusted_snapshot(
                    self.record(), Path(temporary), archives_root=self.archives,
                    expected_uid=os.getuid() + 1,
                )

    def test_mutable_and_symlinked_archive_ancestors_fail_closed(self):
        self.archives.chmod(0o770)
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "trusted_release_archive_not_root_controlled"
        ):
            self.snapshot()
        self.archives.chmod(0o700)
        original = self.root / "trusted-archives-original"
        self.archives.rename(original)
        self.archives.symlink_to(original, target_is_directory=True)
        with self.assertRaisesRegex(
            self.launcher.LauncherError, "trusted_release_archive_unavailable"
        ):
            self.snapshot()

    def test_service_owned_archive_parent_is_not_root_controlled(self):
        production_launcher = load_launcher()
        self.assertEqual(production_launcher.ROOT_OWNER_UID, 0)
        untrusted_uid = max(os.getuid(), self.launcher.ROOT_OWNER_UID) + 1
        metadata = SimpleNamespace(st_mode=stat.S_IFDIR | 0o750, st_uid=untrusted_uid)
        self.assertFalse(
            self.launcher._controlled_directory_metadata(metadata, os.getuid())
        )
        service_metadata = SimpleNamespace(st_mode=stat.S_IFDIR | 0o750, st_uid=1)
        self.assertFalse(
            production_launcher._controlled_directory_metadata(service_metadata, 0)
        )

    def test_crafted_archive_paths_links_and_special_files_are_rejected(self):
        cases = (("../escape", "file"), ("link", "symlink"), ("pipe", "fifo"))
        for name, kind in cases:
            with self.subTest(name=name, kind=kind):
                archive = self.root / f"crafted-{kind}.tar"
                with tarfile.open(archive, "w") as bundle:
                    member = tarfile.TarInfo(name)
                    if kind == "file":
                        member.size = 1
                        bundle.addfile(member, io.BytesIO(b"x"))
                    elif kind == "symlink":
                        member.type = tarfile.SYMTYPE
                        member.linkname = "/etc/shadow"
                        bundle.addfile(member)
                    else:
                        member.type = tarfile.FIFOTYPE
                        bundle.addfile(member)
                destination = self.root / f"extract-{kind}"
                destination.mkdir()
                with self.assertRaises(self.launcher.LauncherError):
                    self.launcher._extract_verified_archive(archive, destination)
        self.assertFalse((self.root / "escape").exists())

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
        archive = self.archives / f"{revision}.tar"
        self.policy.write_text(
            json.dumps(render(self.source, revision, archive), sort_keys=True),
            encoding="utf-8",
        )
        record = self.record(revision)
        self.launcher._safe_active_runtime = lambda: (Path(sys.executable), None)
        with tempfile.TemporaryDirectory(dir=self.root) as temporary:
            snapshot = self.launcher.build_trusted_snapshot(
                record, Path(temporary), archives_root=self.archives,
                expected_uid=os.getuid(),
            )
            result = self.launcher.execute(
                self.launcher.Invocation(revision, plan=True), snapshot
            )
            self.assertEqual(result, 0)
            arguments = json.loads(marker.read_text(encoding="utf-8"))
            self.assertEqual(arguments[0:2], ["--source", str(snapshot)])
            self.assertEqual(arguments[2:], ["deploy", revision, "--plan"])

    def test_python_and_child_environments_are_isolated(self):
        malicious = self.root / "malicious-pythonpath"
        malicious.mkdir()
        marker = self.root / "pythonpath-executed"
        (malicious / "hashlib.py").write_text(
            f"open({str(marker)!r}, 'w').write('executed')\n", encoding="utf-8"
        )
        environment = dict(os.environ)
        environment.update({
            "PATH": str(malicious), "PYTHONPATH": str(malicious),
            "PYTHONHOME": str(malicious), "GIT_DIR": str(malicious),
            "GIT_WORK_TREE": str(malicious), "LD_LIBRARY_PATH": str(malicious),
        })
        result = subprocess.run(
            [str(ROOT / "deploy" / "virtuoso-pilot"), "--help"],
            check=False, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=environment,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker.exists())
        safe = self.launcher._safe_environment()
        for name in (
            "PYTHONPATH", "PYTHONHOME", "LD_PRELOAD", "LD_LIBRARY_PATH",
            "GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG_COUNT", "GIT_EXEC_PATH",
        ):
            self.assertNotIn(name, safe)
        self.assertEqual(safe["PATH"], "/usr/sbin:/usr/bin:/sbin:/bin")

    def test_launcher_contains_no_shell_or_caller_environment_boundary(self):
        source = (ROOT / "deploy" / "virtuoso-pilot").read_text(encoding="utf-8")
        self.assertTrue(source.startswith("#!/usr/bin/python3 -I\n"))
        self.assertNotIn("shell=True", source)
        self.assertNotIn("os.system", source)
        self.assertNotIn("os.environ.get", source)
        self.assertNotIn("/home/", source)
        self.assertIn("shell=False", source)


if __name__ == "__main__":
    unittest.main()
