"""V1 Task 3: per-user Ubuntu installer keeps user data byte-identical.

Builds real releases (git archive + offline venv) from a tiny fixture repository
into a temporary XDG layout. systemctl is a recording fake; nothing touches the
real user session, the real projects root or the network.
"""

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import install_desktop_user as installer  # noqa: E402

FAKE_SETTINGS = '''
class Settings:
    @classmethod
    def from_environment(cls, values):
        assert values["VIRTUOSO_WEB_LEGACY_TCP_PRINCIPAL"] == "true", values
        assert values["VIRTUOSO_REPOSITORY_ROOT"].endswith("/app"), values
        return cls()
'''

FAKE_SYSTEMCTL = '''#!/bin/sh
echo "$*" >> "{log}"
if [ "$2" = "is-active" ]; then exit {active}; fi
exit 0
'''


def git(repository, *arguments):
    subprocess.run(
        ["git", "-C", str(repository), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         *arguments],
        check=True, capture_output=True,
    )


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self._umask = os.umask(0o022)
        os.umask(self._umask)
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        for relative, body in {
            "requirements.txt": "", "requirements-desktop.txt": "",
            "virtuoso/__init__.py": "", "virtuoso/configuration.py": FAKE_SETTINGS,
            "scripts/run_pilot_service.py": "", "bin/virtuoso-desktop": "",
        }.items():
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        git(self.source, "init", "-q")
        git(self.source, "add", ".")
        git(self.source, "commit", "-q", "-m", "one")
        self.first = self.head()
        self.projects = self.root / "projects"
        (self.projects / "demo" / ".ai").mkdir(parents=True)
        (self.projects / "demo" / ".ai" / "meta.json").write_text('{"x": 1}', encoding="utf-8")
        (self.projects / "demo" / "link").symlink_to("missing-target")
        self.data_before = installer.manifest(self.projects)
        self.environ = {
            "HOME": os.environ.get("HOME", str(self.root)),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "XDG_DATA_HOME": str(self.root / "data"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
        }
        self.layout = installer.Layout.for_user(self.environ)

    def tearDown(self):
        os.umask(self._umask)
        self.temporary.cleanup()

    def head(self):
        return subprocess.run(["git", "-C", str(self.source), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()

    def second_commit(self):
        (self.source / "NEW").write_text("2", encoding="utf-8")
        git(self.source, "add", ".")
        git(self.source, "commit", "-q", "-m", "two")
        return self.head()

    def install(self, *extra, systemctl=None):
        arguments = ["--source", str(self.source), "--offline", "--python", sys.executable]
        if systemctl is None:
            arguments.append("--no-systemd")
        else:
            arguments += ["--systemctl", str(systemctl)]
        return self.main(*extra, *arguments)

    def main(self, *arguments):
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environ, clear=True), \
                contextlib.redirect_stdout(output):
            code = installer.main(list(arguments))
        self.output = output.getvalue()
        return code

    def fake_systemctl(self, *, active):
        log = self.root / "systemctl.log"
        script = self.root / "systemctl"
        script.write_text(FAKE_SYSTEMCTL.format(log=log, active=0 if active else 3), encoding="utf-8")
        script.chmod(0o755)
        return script, log

    def target(self, link):
        return link.resolve().name

    def assertDataUnchanged(self):
        self.assertEqual(installer.manifest(self.projects), self.data_before)

    def test_first_install_creates_private_layout_and_keeps_data(self):
        self.assertEqual(self.install("--projects-root", str(self.projects), "--port", "8123"), 0, self.output)
        env = self.layout.env_file
        self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)
        values = installer.parse_env_file(env)
        self.assertEqual(values["VIRTUOSO_PROJECTS_ROOT"], str(self.projects.resolve()))
        self.assertEqual(values["VIRTUOSO_WEB_HOST"], "127.0.0.1")
        self.assertEqual(values["VIRTUOSO_WEB_PORT"], "8123")
        self.assertEqual(values["PATH"], values["VIRTUOSO_AGENT_PATH"])
        self.assertEqual(values["VIRTUOSO_AGENT_POLICY_BASELINE"], "desktop")
        release = self.layout.releases / self.first[:12]
        self.assertEqual(self.target(self.layout.current), release.name)
        self.assertEqual(stat.S_IMODE(release.stat().st_mode), 0o700)
        self.assertEqual(json.loads((release / "RELEASE.json").read_text())["commit"], self.first)
        self.assertTrue((release / "app" / "virtuoso" / "configuration.py").is_file())
        self.assertFalse(self.layout.previous.exists())
        unit = self.layout.unit_file.read_text()
        self.assertIn(installer.MARKER, unit)
        self.assertIn("Environment=VIRTUOSO_AGENT_POLICY_BASELINE=desktop", unit)
        self.assertIn(f"EnvironmentFile={env}", unit)
        self.assertLess(
            unit.index("Environment=VIRTUOSO_AGENT_POLICY_BASELINE=desktop"),
            unit.index(f"EnvironmentFile={env}"),
        )
        self.assertIn("current/app/scripts/run_pilot_service.py", unit)
        self.assertIn("--server http://127.0.0.1:8123", self.layout.desktop_file.read_text())
        backups = list(self.layout.backups.iterdir())
        self.assertEqual(len(backups), 1)
        recorded = json.loads((backups[0] / "manifest.json").read_text())["files"]
        self.assertEqual(recorded, self.data_before)
        self.assertEqual(recorded["demo/link"], "symlink:missing-target")
        self.assertDataUnchanged()

    def test_upgrade_rollback_and_reuse(self):
        self.assertEqual(self.install("--projects-root", str(self.projects)), 0, self.output)
        second = self.second_commit()
        self.assertEqual(self.install(), 0, self.output)
        self.assertEqual(self.target(self.layout.current), second[:12])
        self.assertEqual(self.target(self.layout.previous), self.first[:12])
        self.assertEqual(self.main("rollback", "--no-systemd"), 0, self.output)
        self.assertEqual(self.target(self.layout.current), self.first[:12])
        self.assertEqual(self.target(self.layout.previous), second[:12])
        self.assertEqual(self.install("--ref", second), 0, self.output)
        self.assertIn("already built; reusing it", self.output)
        self.assertEqual(self.target(self.layout.current), second[:12])
        self.assertEqual(len(list(self.layout.backups.iterdir())), 4)
        self.assertDataUnchanged()

    def test_data_change_during_install_stops_and_restores_links(self):
        self.assertEqual(self.install("--projects-root", str(self.projects)), 0, self.output)
        self.second_commit()
        original = installer.switch_current

        def switch_and_touch(layout, release):
            result = original(layout, release)
            (self.projects / "demo" / ".ai" / "meta.json").write_text('{"x": 2}', encoding="utf-8")
            return result

        with mock.patch.object(installer, "switch_current", switch_and_touch):
            self.assertEqual(self.install(), 1)
        self.assertIn("changed: demo/.ai/meta.json", self.output)
        self.assertEqual(self.target(self.layout.current), self.first[:12])
        self.assertFalse(self.layout.previous.is_symlink())
        self.assertIn("stopped without starting the service", self.output)

    def test_existing_env_file_is_kept_tightened_and_not_contradicted(self):
        self.assertEqual(self.install("--projects-root", str(self.projects)), 0, self.output)
        before = self.layout.env_file.read_text()
        self.layout.env_file.chmod(0o644)
        self.assertEqual(self.install("--projects-root", str(self.root / "elsewhere")), 1)
        self.assertIn("differs from VIRTUOSO_PROJECTS_ROOT", self.output)
        self.assertEqual(self.install("--port", "9999"), 1)
        self.assertEqual(self.install(), 0, self.output)
        self.assertEqual(stat.S_IMODE(self.layout.env_file.stat().st_mode), 0o600)
        self.assertEqual(self.layout.env_file.read_text(), before)
        self.assertFalse((self.root / "elsewhere").exists())

    def test_desktop_profile_is_set_in_new_env_file_and_unit(self):
        self.assertEqual(self.install("--projects-root", str(self.projects)), 0, self.output)
        values = installer.parse_env_file(self.layout.env_file)
        self.assertEqual(values["VIRTUOSO_DEPLOYMENT_PROFILE"], "desktop")
        unit = self.layout.unit_file.read_text()
        self.assertIn("Environment=VIRTUOSO_DEPLOYMENT_PROFILE=desktop", unit)
        self.assertLess(
            unit.index("Environment=VIRTUOSO_DEPLOYMENT_PROFILE=desktop"),
            unit.index(f"EnvironmentFile={self.layout.env_file}"),
        )

    def test_older_env_file_gets_missing_desktop_keys_appended_only(self):
        self.assertEqual(self.install("--projects-root", str(self.projects)), 0, self.output)
        lines = [
            line for line in self.layout.env_file.read_text().splitlines()
            if not line.startswith(("VIRTUOSO_AGENT_POLICY_BASELINE=", "VIRTUOSO_DEPLOYMENT_PROFILE="))
        ]
        older = "\n".join(lines) + "\n"
        self.layout.env_file.write_text(older)
        self.assertEqual(self.install(), 0, self.output)
        after = self.layout.env_file.read_text()
        self.assertTrue(after.startswith(older))
        values = installer.parse_env_file(self.layout.env_file)
        self.assertEqual(values["VIRTUOSO_AGENT_POLICY_BASELINE"], "desktop")
        self.assertEqual(values["VIRTUOSO_DEPLOYMENT_PROFILE"], "desktop")
        self.assertEqual(stat.S_IMODE(self.layout.env_file.stat().st_mode), 0o600)
        self.assertEqual(self.install(), 0, self.output)
        self.assertEqual(self.layout.env_file.read_text(), after)

    def test_explicit_env_values_are_never_overwritten(self):
        self.assertEqual(self.install("--projects-root", str(self.projects)), 0, self.output)
        lines = [
            "VIRTUOSO_AGENT_POLICY_BASELINE=pilot"
            if line.startswith("VIRTUOSO_AGENT_POLICY_BASELINE=") else line
            for line in self.layout.env_file.read_text().splitlines()
            if not line.startswith("VIRTUOSO_DEPLOYMENT_PROFILE=")
        ]
        self.layout.env_file.write_text("\n".join(lines) + "\n")
        self.assertEqual(self.install(), 0, self.output)
        values = installer.parse_env_file(self.layout.env_file)
        self.assertEqual(values["VIRTUOSO_AGENT_POLICY_BASELINE"], "pilot")
        self.assertEqual(values["VIRTUOSO_DEPLOYMENT_PROFILE"], "desktop")

    def test_foreign_unit_file_is_never_overwritten(self):
        self.layout.unit_dir.mkdir(parents=True)
        self.layout.unit_file.write_text("[Service]\nExecStart=/bin/true\n")
        self.assertEqual(self.install("--projects-root", str(self.projects)), 1)
        self.assertIn("was not written by this installer", self.output)
        self.assertEqual(self.layout.unit_file.read_text(), "[Service]\nExecStart=/bin/true\n")
        self.assertFalse(self.layout.current.exists())

    def test_uninstall_needs_yes_and_keeps_data_backups_and_env(self):
        self.assertEqual(self.install("--projects-root", str(self.projects)), 0, self.output)
        self.assertEqual(self.main("uninstall", "--no-systemd"), 1)
        self.assertTrue(self.layout.releases.exists())
        self.assertEqual(self.main("uninstall", "--no-systemd", "--yes"), 0, self.output)
        for removed in (self.layout.releases, self.layout.current, self.layout.unit_file,
                        self.layout.desktop_file):
            self.assertFalse(removed.exists() or removed.is_symlink(), removed)
        self.assertTrue(self.layout.env_file.is_file())
        self.assertEqual(len(list(self.layout.backups.iterdir())), 1)
        self.assertDataUnchanged()

    def test_systemd_calls_for_inactive_service(self):
        systemctl, log = self.fake_systemctl(active=False)
        self.assertEqual(self.install("--projects-root", str(self.projects), "--enable",
                                      systemctl=systemctl), 0, self.output)
        self.assertEqual(log.read_text().splitlines(), [
            "--user is-active --quiet virtuoso.service",
            "--user daemon-reload",
            "--user enable virtuoso.service",
        ])

    def test_running_service_is_stopped_before_and_restarted_after_the_switch(self):
        systemctl, log = self.fake_systemctl(active=True)
        with mock.patch.object(installer, "wait_healthy") as healthy:
            self.assertEqual(self.install("--projects-root", str(self.projects),
                                          systemctl=systemctl), 0, self.output)
        self.assertEqual(log.read_text().splitlines(), [
            "--user is-active --quiet virtuoso.service",
            "--user stop virtuoso.service",
            "--user daemon-reload",
            "--user start virtuoso.service",
        ])
        healthy.assert_called_once_with("8000")

    def test_root_and_bad_port_are_refused(self):
        with mock.patch.object(installer.os, "geteuid", return_value=0):
            self.assertEqual(self.main("check"), 2)
        self.assertEqual(self.main("--port", "80"), 2)
        self.assertFalse(self.layout.prefix.exists())


class HelperTests(unittest.TestCase):
    def test_manifest_difference(self):
        self.assertEqual(
            installer.manifest_difference({"a": "1", "b": "2", "c": "3"}, {"a": "1", "b": "9", "d": "4"}),
            ["changed: b", "missing: c", "added: d"],
        )

    def test_agent_path_lists_agent_dirs_then_system_dirs_without_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            bin_dir = Path(directory) / "bin"
            bin_dir.mkdir()
            for name in ("claude", "codex"):
                executable = bin_dir / name
                executable.write_text("#!/bin/sh\n")
                executable.chmod(0o755)
            value = installer.agent_path({"PATH": f"{bin_dir}:/usr/bin:/bin"})
        parts = value.split(":")
        self.assertEqual(parts[0], str(bin_dir))
        self.assertEqual(len(parts), len(set(parts)))
        for directory in installer.SYSTEM_PATH:
            self.assertIn(directory, parts)

    def test_unit_paths_with_unsafe_characters_are_refused(self):
        layout = installer.Layout.for_user({"HOME": "/home/x", "XDG_DATA_HOME": "/home/x/da$ta"})
        with self.assertRaises(installer.InstallError):
            installer.unit_body(layout)


if __name__ == "__main__":
    unittest.main()
