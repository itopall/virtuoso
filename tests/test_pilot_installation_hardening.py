import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from virtuoso.agents.registry import AgentRegistry
from virtuoso.configuration import Settings
from virtuoso.core.validation import ValidationProfile
from virtuoso.pilot_installation import PilotInstallLayout, PilotInstallationError
from virtuoso.pilot_operations import (
    _authorization_example_state,
    run_host_preflight,
    settings_from_env_file,
)
from virtuoso.storage.locking import process_is_alive
from scripts.relocate_pilot_venv import relocate
from scripts.normalize_pilot_venv_permissions import normalize_venv_permissions
from scripts.render_pilot_validation_config import main as render_validation_config
from scripts.run_pilot_service import _shutdown_children
from scripts.write_deployment_identity import main as write_deployment_identity


ROOT = Path(__file__).resolve().parents[1]


class PilotInstallationHardeningTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def _layout(self):
        return PilotInstallLayout(
            self.root / "opt" / "virtuoso",
            self.root / "etc" / "virtuoso",
            self.root / "var" / "lib" / "virtuoso" / "projects",
            self.root / "opt" / "virtuoso-agent-runtime",
        )

    def test_canonical_installed_layout_satisfies_workspace_containment(self):
        layout = self._layout()
        rendered = layout.render_environment(
            (ROOT / "config" / "pilot.env.example").read_text(encoding="utf-8")
        )
        env_path = self.root / "pilot.env"
        env_path.write_text(rendered, encoding="utf-8")
        settings = settings_from_env_file(env_path)
        self.assertTrue(settings.worktree_root.is_relative_to(settings.projects_root))
        self.assertTrue(settings.integration_root.is_relative_to(settings.projects_root))
        self.assertEqual(
            settings.authorization_config,
            layout.config_dir / "authorization.pilot.json",
        )
        self.assertFalse(settings.remote_delivery_enabled)
        self.assertFalse(settings.github_pr_enabled)
        self.assertEqual(settings.max_parallel_tasks, 1)

    def test_pilot_validation_template_uses_active_release_python(self):
        layout = self._layout()
        rendered = layout.render_validation_configuration(
            (ROOT / "config" / "validation.pilot.example.json").read_text(
                encoding="utf-8"
            )
        )
        output = self.root / "validation.json"
        output.write_text(rendered, encoding="utf-8")

        profile = ValidationProfile.from_file(output)

        self.assertFalse(profile.allow_no_checks)
        self.assertEqual(len(profile.checks), 1)
        check = profile.checks[0]
        self.assertEqual(check.name, "python-unittest-discovery")
        self.assertEqual(
            check.command,
            [
                str(layout.current_pointer / "venv" / "bin" / "python"),
                "-m",
                "unittest",
                "discover",
            ],
        )
        self.assertEqual(check.working_directory, "task_workspace")
        self.assertEqual(check.timeout_seconds, 120)
        self.assertTrue(check.required)
        self.assertEqual(check.environment["PYTHONNOUSERSITE"], "1")
        self.assertEqual(check.environment["PYTHONPATH"], "")

    def test_operator_validation_renderer_creates_new_schema_checked_candidate(self):
        output = self.root / "candidate" / "validation.json"
        current = self.root / "opt" / "virtuoso-current"

        result = render_validation_config([
            "--current-pointer", str(current),
            "--output", str(output),
        ])

        self.assertEqual(result, 0)
        profile = ValidationProfile.from_file(output)
        self.assertEqual(len(profile.checks), 1)
        self.assertEqual(
            profile.checks[0].command[0],
            str(current.absolute() / "venv" / "bin" / "python"),
        )
        self.assertEqual(
            render_validation_config([
                "--current-pointer", str(current),
                "--output", str(output),
            ]),
            2,
        )
        sentinel = self.root / "sentinel.json"
        sentinel.write_text("preserve\n", encoding="utf-8")
        linked_output = self.root / "linked-validation.json"
        linked_output.symlink_to(sentinel)
        self.assertEqual(
            render_validation_config([
                "--current-pointer", str(current),
                "--output", str(linked_output),
            ]),
            2,
        )
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "preserve\n")
        self.assertTrue(linked_output.is_symlink())

    def test_install_ownership_intent_preserves_private_runtime_boundaries(self):
        intent = self._layout().ownership_intent("virtuoso", "virtuoso")
        config = intent[str(self._layout().config_dir / "virtuoso.env")]
        runtime = intent[str(self._layout().projects_root / ".virtuoso")]
        worktrees = intent[str(self._layout().worktree_root)]
        integration = intent[str(self._layout().integration_root)]
        pilot = intent[str(self._layout().pilot_root)]
        deployment = intent[str(self._layout().deployment_identity)]
        application = intent[str(self._layout().prefix)]
        venv = intent[str(self._layout().venv_root)]
        self.assertEqual(config, {
            "owner": "root", "group": "virtuoso", "mode": "0640",
            "service_writable": False, "purpose": "active service environment",
        })
        self.assertEqual(runtime["owner"], "virtuoso")
        self.assertEqual(runtime["mode"], "0700")
        self.assertTrue(runtime["service_writable"])
        self.assertEqual(worktrees["mode"], "0700")
        self.assertEqual(integration["mode"], "0700")
        self.assertEqual(pilot["mode"], "0750")
        self.assertIn("service-group-readable", pilot["purpose"])
        self.assertEqual(deployment["mode"], "0600")
        self.assertEqual(application["owner"], "root")
        self.assertFalse(application["service_writable"])
        self.assertEqual(venv["owner"], "root")
        self.assertEqual(venv["group"], "virtuoso")
        self.assertEqual(venv["mode"], "0750/0640")
        self.assertFalse(venv["service_writable"])
        service_home = intent[str(self._layout().service_home)]
        self.assertEqual(service_home["mode"], "0700")

    def test_install_layout_rejects_overlapping_privilege_boundaries(self):
        with self.assertRaisesRegex(PilotInstallationError, "must not be nested"):
            PilotInstallLayout(
                Path("/opt/virtuoso"), Path("/etc/virtuoso"),
                Path("/var/lib/virtuoso/projects"), Path("/opt/virtuoso/runtime"),
            )

    def test_active_authorization_name_and_example_content_are_distinct(self):
        layout = self._layout()
        active = layout.active_authorization
        active.parent.mkdir(parents=True)
        template = ROOT / "config" / "authorization.pilot.example.json"
        active.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
        installed_template = layout.active_app_root / "config" / template.name
        installed_template.parent.mkdir(parents=True)
        installed_template.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
        env = layout.render_environment(
            (ROOT / "config" / "pilot.env.example").read_text(encoding="utf-8")
        )
        env_path = self.root / "pilot.env"
        env_path.write_text(env, encoding="utf-8")
        settings = settings_from_env_file(env_path)
        example, reason = _authorization_example_state(settings)
        self.assertTrue(example)
        self.assertEqual(reason, "example_content")

        payload = json.loads(active.read_text(encoding="utf-8"))
        payload["principals"]["operator:pilot"]["display_name"] = "Site Operator"
        active.write_text(json.dumps(payload), encoding="utf-8")
        example, reason = _authorization_example_state(settings)
        self.assertFalse(example)
        self.assertEqual(reason, "customized_active_content")
        installed_template.unlink()
        example, reason = _authorization_example_state(settings)
        self.assertTrue(example)
        self.assertEqual(reason, "reference_content_unavailable")

    def test_agent_absolute_executable_and_runtime_minimum_are_enforced(self):
        agent = self.root / "agent"
        node = self.root / "node"
        agent.write_text("#!/bin/sh\necho agent-cli-1.2.3\n", encoding="utf-8")
        node.write_text("#!/bin/sh\necho v22.23.2\n", encoding="utf-8")
        agent.chmod(0o755)
        node.chmod(0o755)
        config = self.root / "agents.json"
        config.write_text(json.dumps({
            "schema_version": 1,
            "default_agent": "future-agent",
            "agents": {
                "future-agent": {
                    "adapter": "virtuoso.agents.codex:CodexAdapter",
                    "enabled": True,
                    "executable": str(agent),
                    "provisioning_mode": "external",
                    "runtime_requirements": [{
                        "name": "node",
                        "executable": str(node),
                        "version_arguments": ["--version"],
                        "minimum_version": "16.0.0",
                    }],
                }
            },
        }), encoding="utf-8")
        registry = AgentRegistry.from_file(config)
        available = registry.detect("future-agent")
        self.assertTrue(available.available)
        self.assertEqual(Path(available.executable), agent)
        self.assertIn("1.2.3", available.version)

        node.write_text("#!/bin/sh\necho v12.22.9\n", encoding="utf-8")
        denied = registry.detect("future-agent")
        self.assertFalse(denied.available)
        self.assertIn("minimum 16.0.0", denied.reason)

    def test_pilot_agent_template_is_service_safe_and_data_driven(self):
        layout = self._layout()
        rendered = layout.render_agent_configuration(
            (ROOT / "config" / "agents.pilot.example.json").read_text(encoding="utf-8")
        )
        path = self.root / "agents.json"
        path.write_text(rendered, encoding="utf-8")
        registry = AgentRegistry.from_file(path)
        self.assertEqual(set(registry.keys()), {"claude-code", "codex"})
        all_definitions = {
            item.key: item for item in registry.definitions(enabled_only=False)
        }
        self.assertFalse(all_definitions["antigravity"].enabled)
        self.assertEqual(all_definitions["antigravity"].capabilities, ())
        self.assertEqual(all_definitions["claude-code"].fallback, ["codex"])
        for definition in registry.definitions():
            self.assertTrue(Path(definition.executable).is_absolute())
            self.assertTrue(str(definition.executable).startswith(str(layout.agent_runtime_root)))
            self.assertNotIn("/home/", definition.executable)
        codex = registry.get_definition("codex")
        self.assertEqual(codex.runtime_requirements[0].minimum_version, "16.0.0")

    def test_preflight_fails_enabled_but_unavailable_agent_with_diagnostics(self):
        config_root = self.root / "config"
        config_root.mkdir()
        agent_config = config_root / "agents.json"
        missing = self.root / "agent-runtime" / "bin" / "missing-agent"
        agent_config.write_text(json.dumps({
            "schema_version": 1,
            "default_agent": "missing",
            "agents": {
                "missing": {
                    "adapter": "virtuoso.agents.codex:CodexAdapter",
                    "enabled": True,
                    "executable": str(missing),
                    "provisioning_mode": "external",
                }
            },
        }), encoding="utf-8")
        for name in (
            "validation.json", "retention.json", "analyzers.json",
            "reviewers.json", "planners.json",
        ):
            shutil.copy2(ROOT / "config" / name, config_root / name)
        auth = json.loads(
            (ROOT / "config" / "authorization.pilot.example.json").read_text(
                encoding="utf-8"
            )
        )
        auth["principals"]["operator:pilot"]["display_name"] = "Site Operator"
        (config_root / "authorization.pilot.json").write_text(
            json.dumps(auth), encoding="utf-8"
        )
        projects = self.root / "projects"
        projects.mkdir()
        settings = Settings.from_environment({
            "VIRTUOSO_REPOSITORY_ROOT": str(ROOT),
            "VIRTUOSO_PROJECTS_ROOT": str(projects),
            "VIRTUOSO_AGENT_CONFIG": str(agent_config),
            "VIRTUOSO_AUTHORIZATION_CONFIG": str(config_root / "authorization.pilot.json"),
            "VIRTUOSO_VALIDATION_CONFIG": str(config_root / "validation.json"),
            "VIRTUOSO_RETENTION_CONFIG": str(config_root / "retention.json"),
            "VIRTUOSO_ANALYZER_CONFIG": str(config_root / "analyzers.json"),
            "VIRTUOSO_REVIEWER_CONFIG": str(config_root / "reviewers.json"),
            "VIRTUOSO_PLANNER_CONFIG": str(config_root / "planners.json"),
        })
        report = run_host_preflight(
            settings, minimum_free_gb=0, hard_fail_free_gb=0
        )
        check = next(item for item in report.checks if item.name == "agent_executables")
        self.assertEqual(check.status.value, "FAIL")
        self.assertEqual(check.details["unavailable"], ["missing"])
        self.assertFalse(check.details["agents"][0]["available"])
        self.assertIn("Executable not found", check.details["agents"][0]["reason"])

    def test_missing_venv_prerequisite_leaves_no_installation_state(self):
        fake_python = self.root / "python-without-venv"
        fake_python.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = \"-c\" ]; then exec python3 \"$@\"; fi\n"
            "if [ \"$1\" = \"-m\" ] && [ \"$2\" = \"venv\" ]; then exit 1; fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        fake_python.chmod(0o755)
        prefix = self.root / "opt" / "virtuoso"
        config = self.root / "etc" / "virtuoso"
        projects = self.root / "var" / "projects"
        runtime = self.root / "opt" / "agent-runtime"
        result = subprocess.run(
            [
                "bash", str(ROOT / "scripts" / "install_pilot.sh"),
                "--python", str(fake_python),
                "--prefix", str(prefix),
                "--config-dir", str(config),
                "--projects-root", str(projects),
                "--agent-runtime-root", str(runtime),
                "--check-prerequisites-only",
            ],
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 3)
        self.assertIn("python", result.stderr.lower())
        self.assertIn("venv", result.stderr.lower())
        self.assertIn("before any installation state", result.stderr)
        for path in (prefix, config, projects, runtime):
            self.assertFalse(path.exists())

    def test_existing_incomplete_and_complete_prefixes_are_never_overwritten(self):
        script = ROOT / "scripts" / "install_pilot.sh"
        for complete, phrase in ((False, "incomplete or unmanaged"), (True, "already exists")):
            prefix = self.root / ("complete" if complete else "partial")
            prefix.mkdir()
            if complete:
                (prefix / "INSTALLATION.json").write_text("{}", encoding="utf-8")
            result = subprocess.run(
                ["bash", str(script), "--prefix", str(prefix)],
                check=False, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn(phrase, result.stderr)
            self.assertTrue(prefix.exists())

    def test_installer_and_systemd_encode_hardened_service_contract(self):
        installer = (ROOT / "scripts" / "install_pilot.sh").read_text(encoding="utf-8")
        unit = (ROOT / "deploy" / "systemd" / "virtuoso.service").read_text(encoding="utf-8")
        launcher = (ROOT / "scripts" / "run_pilot_service.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('install -d -o root -g "$service_group" -m 0750 "$config_dir"', installer)
        self.assertIn(
            'install -d -o root -g root -m 0755 "$release_trust_parent"',
            installer,
        )
        self.assertIn(
            'release_trust_parent=/var/lib/virtuoso',
            installer,
        )
        private_directories = (
            'install -d -o "$service_user" -g "$service_group" -m 0700 \\\n'
            '  "$projects_root/.virtuoso" \\\n'
            '  "$projects_root/.virtuoso/worktrees" \\\n'
            '  "$projects_root/.virtuoso/integration"'
        )
        self.assertIn(private_directories, installer)
        self.assertIn(
            'install -d -o "$service_user" -g "$service_group" -m 0750 \\\n'
            '  "$projects_root/.virtuoso/pilot"',
            installer,
        )
        self.assertIn(
            'install -o "$service_user" -g "$service_group" -m 0600 \\\n'
            '  "$stage_root/identity/.virtuoso/pilot/deployment.json"',
            installer,
        )
        self.assertIn('authorization.pilot.json', installer)
        self.assertIn('.virtuoso-install.', installer)
        self.assertIn('normalize_pilot_venv_permissions.py', installer)
        self.assertNotIn('chown -R root:root "$payload"', installer)
        self.assertNotIn("chmod 777", installer)
        self.assertNotIn("/home/", installer)
        self.assertIn("ProtectSystem=strict", unit)
        self.assertIn("User=virtuoso", unit)
        self.assertIn("/opt/virtuoso-agent-runtime/bin", unit)
        self.assertIn("HOME=/var/lib/virtuoso/service-home", unit)
        self.assertIn("cwd=application_root", launcher)
        self.assertIn("shell=False", launcher)
        self.assertNotIn("PYTHONPATH", launcher)
        self.assertNotIn("/home/", unit)

    def test_pilot_launcher_resolves_children_from_installed_root_without_pythonpath(self):
        application_root = self.root / "installed" / "app"
        scripts_root = application_root / "scripts"
        package_root = application_root / "virtuoso"
        markers_root = self.root / "markers"
        unrelated_cwd = self.root / "unrelated-cwd"
        scripts_root.mkdir(parents=True)
        package_root.mkdir()
        markers_root.mkdir()
        unrelated_cwd.mkdir()
        shutil.copy2(
            ROOT / "scripts" / "run_pilot_service.py",
            scripts_root / "run_pilot_service.py",
        )
        (package_root / "__init__.py").write_text("", encoding="utf-8")
        (package_root / "configuration.py").write_text(
            "import os\n"
            "from pathlib import Path\n"
            "class Settings:\n"
            "    @classmethod\n"
            "    def from_environment(cls, env=None):\n"
            "        value = cls()\n"
            "        values = env or os.environ\n"
            "        value.repository_root = Path(values['VIRTUOSO_REPOSITORY_ROOT'])\n"
            "        value.supervisor_enabled = True\n"
            "        value.supervisor_drain_seconds = 1\n"
            "        value.cancel_grace_seconds = 1\n"
            "        return value\n",
            encoding="utf-8",
        )
        child_source = (
            "import json, os, signal, time\n"
            "from pathlib import Path\n"
            "running = True\n"
            "def stop(signum, frame):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "marker = Path(os.environ['VIRTUOSO_TEST_MARKERS']) / MARKER_NAME\n"
            "marker.write_text(json.dumps({\n"
            "    'pid': os.getpid(),\n"
            "    'cwd': os.getcwd(),\n"
            "    'source': str(Path(__file__).resolve()),\n"
            "    'pythonpath': os.environ.get('PYTHONPATH'),\n"
            "}), encoding='utf-8')\n"
            "while running:\n"
            "    time.sleep(0.02)\n"
        )
        (package_root / "supervisor.py").write_text(
            "MARKER_NAME = 'supervisor.json'\n" + child_source,
            encoding="utf-8",
        )
        (application_root / "server.py").write_text(
            "MARKER_NAME = 'server.json'\n" + child_source,
            encoding="utf-8",
        )
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "VIRTUOSO_REPOSITORY_ROOT": str(application_root),
            "VIRTUOSO_TEST_MARKERS": str(markers_root),
        }
        process = subprocess.Popen(
            [sys.executable, str(scripts_root / "run_pilot_service.py")],
            cwd=unrelated_cwd,
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            marker_paths = [
                markers_root / "supervisor.json",
                markers_root / "server.json",
            ]
            deadline = time.monotonic() + 5
            while (
                not all(path.exists() for path in marker_paths)
                and process.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
            self.assertIsNone(process.poll())
            self.assertTrue(all(path.exists() for path in marker_paths))
            process.terminate()
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, stdout + stderr)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)

        supervisor = json.loads(
            (markers_root / "supervisor.json").read_text(encoding="utf-8")
        )
        server = json.loads(
            (markers_root / "server.json").read_text(encoding="utf-8")
        )
        self.assertEqual(supervisor["cwd"], str(application_root))
        self.assertEqual(server["cwd"], str(application_root))
        self.assertEqual(
            supervisor["source"], str(package_root / "supervisor.py")
        )
        self.assertEqual(server["source"], str(application_root / "server.py"))
        self.assertIsNone(supervisor["pythonpath"])
        self.assertIsNone(server["pythonpath"])
        self.assertFalse(process_is_alive(supervisor["pid"]))
        self.assertFalse(process_is_alive(server["pid"]))

    def test_launcher_shutdown_orders_supervisor_drain_before_web_stop(self):
        events = []

        class Child:
            def __init__(self, name):
                self.name = name
                self.running = True

            def poll(self):
                return None if self.running else 0

            def terminate(self):
                events.append(f"terminate:{self.name}")

            def wait(self, timeout):
                events.append(f"wait:{self.name}:{timeout}")
                self.running = False
                return 0

        settings = type(
            "SettingsFixture",
            (),
            {"supervisor_drain_seconds": 3, "cancel_grace_seconds": 2},
        )()

        self.assertTrue(
            _shutdown_children(Child("supervisor"), Child("server"), settings)
        )
        self.assertEqual(
            events,
            [
                "terminate:supervisor",
                "wait:supervisor:7",
                "terminate:server",
                "wait:server:5",
            ],
        )

    def test_deployment_identity_and_build_record_share_persistent_identity(self):
        projects = self.root / "projects"
        build = self.root / "BUILD.json"
        result = write_deployment_identity([
            "--projects-root", str(projects),
            "--revision", "a" * 40,
            "--build-file", str(build),
        ])
        self.assertEqual(result, 0)
        state = json.loads(
            (projects / ".virtuoso" / "pilot" / "deployment.json").read_text(encoding="utf-8")
        )
        self.assertEqual(json.loads(build.read_text(encoding="utf-8")), state)
        self.assertTrue(state["deployment_id"].startswith("deployment-"))

    def test_staged_venv_launcher_is_relocated_to_committed_prefix(self):
        venv = self.root / "stage" / "payload" / "venv"
        bin_root = venv / "bin"
        bin_root.mkdir(parents=True)
        launcher = bin_root / "pip"
        launcher.write_text(f"#!{venv}/bin/python\nprint('ok')\n", encoding="utf-8")
        launcher.chmod(0o755)
        destination = self.root / "opt" / "virtuoso" / "venv"
        self.assertEqual(relocate(venv, venv, destination), 1)
        self.assertTrue(launcher.read_text(encoding="utf-8").startswith(f"#!{destination}"))
        self.assertEqual(oct(launcher.stat().st_mode & 0o777), "0o755")

    def test_clean_staged_venv_commit_is_group_readable_and_symlink_safe(self):
        stage_payload = self.root / ".install-stage" / "payload"
        venv = stage_payload / "venv"
        final_prefix = self.root / "opt" / "virtuoso"
        final_venv = final_prefix / "venv"
        subprocess.run(
            ["python3", "-m", "venv", str(venv)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        pyvenv = venv / "pyvenv.cfg"
        pyvenv.chmod(0o600)
        package_file = next(
            path for path in (venv / "lib").rglob("pip/__init__.py")
            if path.is_file()
        )
        package_file.chmod(0o600)
        entry_point = venv / "bin" / "pip"
        entry_point.chmod(0o700)
        world_writable = venv / "lib" / "world-writable-fixture.py"
        world_writable.write_text("value = 1\n", encoding="utf-8")
        world_writable.chmod(0o666)

        python_link = next(
            path for path in (venv / "bin").iterdir()
            if path.name.startswith("python") and path.is_symlink()
        )
        pyvenv_relative = pyvenv.relative_to(venv)
        package_relative = package_file.relative_to(venv)
        entry_point_relative = entry_point.relative_to(venv)
        world_writable_relative = world_writable.relative_to(venv)
        python_link_relative = python_link.relative_to(venv)
        external_python = python_link.resolve()
        external_metadata = external_python.stat()
        link_metadata = python_link.lstat()

        relocate(venv, venv, final_venv)
        result = normalize_venv_permissions(
            venv, owner_uid=os.getuid(), group_gid=os.getgid()
        )
        self.assertFalse(final_prefix.exists())
        final_prefix.parent.mkdir(parents=True)
        stage_payload.rename(final_prefix)
        venv = final_venv
        pyvenv = venv / pyvenv_relative
        package_file = venv / package_relative
        entry_point = venv / entry_point_relative
        world_writable = venv / world_writable_relative
        python_link = venv / python_link_relative

        self.assertGreater(result["files"], 0)
        self.assertFalse(result["symlinks_followed"])
        self.assertEqual(stat.S_IMODE(pyvenv.stat().st_mode), 0o640)
        self.assertEqual(pyvenv.stat().st_gid, os.getgid())
        self.assertEqual(stat.S_IMODE(package_file.stat().st_mode), 0o640)
        self.assertEqual(package_file.stat().st_gid, os.getgid())
        self.assertEqual(stat.S_IMODE(entry_point.stat().st_mode), 0o750)
        self.assertTrue(entry_point.stat().st_mode & stat.S_IXGRP)
        self.assertEqual(stat.S_IMODE(world_writable.stat().st_mode), 0o640)
        external_metadata_after = external_python.stat()
        self.assertEqual(
            (
                external_metadata_after.st_ino,
                external_metadata_after.st_uid,
                external_metadata_after.st_gid,
                stat.S_IMODE(external_metadata_after.st_mode),
            ),
            (
                external_metadata.st_ino,
                external_metadata.st_uid,
                external_metadata.st_gid,
                stat.S_IMODE(external_metadata.st_mode),
            ),
        )
        self.assertEqual(python_link.lstat().st_ino, link_metadata.st_ino)
        self.assertEqual(python_link.lstat().st_mode, link_metadata.st_mode)

        for directory, names, files in os.walk(venv, followlinks=False):
            for name in [*names, *files]:
                path = Path(directory) / name
                metadata = path.lstat()
                if stat.S_ISLNK(metadata.st_mode):
                    continue
                self.assertFalse(
                    stat.S_IMODE(metadata.st_mode) & stat.S_IWOTH,
                    f"world-writable venv entry: {path}",
                )

        completed = subprocess.run(
            [str(venv / "bin" / "python"), "-c", "import pip; print('IMPORT OK')"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertIn("IMPORT OK", completed.stdout)


if __name__ == "__main__":
    unittest.main()
