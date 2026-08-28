import grp
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from virtuoso.core.authorization import Principal, development_authorization
from virtuoso.core.pilot import (
    BackupVerificationRecord,
    ConfigValidationReport,
    DeploymentIdentity,
    MaintenanceState,
    PilotCheck,
    PilotCheckStatus,
)
from virtuoso.pilot_host_verification import verify_pilot_host
from virtuoso.core.pilot_release import ReleaseCompatibilityStatus
from virtuoso.release_operations import PilotReleaseError, PilotReleaseManager
from virtuoso.storage.pilot_store import PilotStateStore


ROOT = Path(__file__).resolve().parents[1]
REVISION_A = "1" * 40
REVISION_B = "2" * 40


class PilotReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.config = self.root / "config"
        self.releases = self.root / "releases"
        self.pointer = self.root / "current"
        self.source = self.root / "source"
        self.agent_runtime = self.root / "agents"
        for path in (self.projects, self.config, self.source, self.agent_runtime):
            path.mkdir()
        self.agent_policy = json.loads(
            (ROOT / "config" / "agents.pilot.example.json").read_text(
                encoding="utf-8"
            )
        )
        (self.config / "agents.json").write_text(
            json.dumps(self.agent_policy, sort_keys=True), encoding="utf-8"
        )
        (self.config / "virtuoso.env").write_text(
            f"VIRTUOSO_AGENT_CONFIG={self.config / 'agents.json'}\n"
            "VIRTUOSO_REMOTE_DELIVERY_ENABLED=false\n"
            "VIRTUOSO_GITHUB_PR_ENABLED=false\n",
            encoding="utf-8",
        )
        self.state = PilotStateStore(self.projects)
        self.identity = DeploymentIdentity(
            1, "deployment-test", "24.0-pilot", REVISION_A, 24,
            "2026-08-20T00:00:00+00:00",
        )
        self.state.write_deployment(self.identity)
        self.state.write_maintenance(MaintenanceState(
            1, True, "2026-08-20T00:00:00+00:00", "operator:local",
            "release test", "event-maintenance",
        ))
        self.state.record_verification(BackupVerificationRecord(
            1, "backup-test", "2026-08-20T00:00:00+00:00", None,
            "verified", "sha256:" + "a" * 64, "event-backup",
        ))
        self.project = self.projects / "pilot-project"
        (self.project / ".ai" / "tasks" / "task-history").mkdir(parents=True)
        self.history = self.project / ".ai" / "tasks" / "task-history" / "attempts.json"
        self.history.write_text('{"attempts":[1,2,3]}\n', encoding="utf-8")
        self.principal = Principal.local_operator()
        self.service_user = pwd.getpwuid(os.getuid()).pw_name
        self.service_group = grp.getgrgid(os.getgid()).gr_name
        self.service_state = "inactive"
        self.runner_calls = []
        self.runner_call_details = []
        self.manager = self._manager()

    def tearDown(self):
        self.temporary.cleanup()

    def _manager(self, **changes):
        values = dict(
            projects_root=self.projects,
            config_dir=self.config,
            releases_root=self.releases,
            current_pointer=self.pointer,
            source_root=self.source,
            agent_runtime_root=self.agent_runtime,
            service_user=self.service_user,
            service_group=self.service_group,
            authorization=development_authorization(),
            command_runner=self._runner,
            service_state_probe=lambda: self.service_state,
            revision_resolver=lambda revision: revision,
            release_builder=self._builder,
        )
        values.update(changes)
        return PilotReleaseManager(**values)

    def _write_identity(self, path, identity):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(identity.to_dict(), sort_keys=True) + "\n", encoding="utf-8"
        )

    def _builder(self, staging, final, revision, deployment):
        app = staging / "app"
        venv = staging / "venv"
        (app / "scripts").mkdir(parents=True)
        (app / "config").mkdir()
        (app / "virtuoso").mkdir()
        (app / "virtuoso" / "__init__.py").write_text("", encoding="utf-8")
        (app / "scripts" / "validate_pilot_config.py").write_text("", encoding="utf-8")
        (app / "scripts" / "pilot_preflight.py").write_text("", encoding="utf-8")
        (app / "scripts" / "probe_pilot_release.py").write_text(
            "# release-local compatibility probe\n", encoding="utf-8"
        )
        (app / "scripts" / "run_pilot_service.py").write_text(
            "import subprocess\nsubprocess.Popen([], cwd='.', shell=False)\n",
            encoding="utf-8",
        )
        (app / "config" / "agents.pilot.example.json").write_text(
            json.dumps(self.agent_policy, sort_keys=True), encoding="utf-8"
        )
        (venv / "bin").mkdir(parents=True)
        (venv / "lib" / "site-packages").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("home=test\n", encoding="utf-8")
        os.chmod(venv / "pyvenv.cfg", 0o640)
        os.chown(venv / "pyvenv.cfg", os.getuid(), os.getgid())
        os.symlink(sys.executable, venv / "bin" / "python")
        build = DeploymentIdentity(
            1, deployment.deployment_id, deployment.application_version,
            revision, deployment.architecture_version, "2026-08-20T00:00:00+00:00",
        )
        self._write_identity(app / "BUILD.json", build)
        self._write_identity(staging / "INSTALLATION.json", build)

    @staticmethod
    def _json_result(argv, payload):
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    def _runner(self, argv, **kwargs):
        self.runner_calls.append(tuple(map(str, argv)))
        self.runner_call_details.append((tuple(map(str, argv)), dict(kwargs)))
        joined = " ".join(map(str, argv))
        if "validate_pilot_config.py" in joined:
            return self._json_result(argv, {
                "status": "PASS",
                "checks": [{
                    "name": "agent_policy_compatibility", "status": "PASS"
                }],
            })
        if "pilot_preflight.py" in joined:
            return self._json_result(argv, {
                "status": "PASS",
                "checks": [{"name": "remote_disabled_first", "status": "PASS"}],
            })
        if "probe_pilot_release.py" in joined:
            return self._json_result(argv, {"status": "PASS"})
        return subprocess.CompletedProcess(argv, 0, "Python test\n", "")

    def _legacy(self, *, marker=True):
        legacy = self.root / "legacy"
        app = legacy / "app"
        (app / "scripts").mkdir(parents=True)
        (app / "config").mkdir()
        (app / "virtuoso").mkdir()
        (legacy / "venv" / "bin").mkdir(parents=True)
        (app / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
        (app / "server.py").write_text("# server\n", encoding="utf-8")
        (app / "virtuoso" / "__init__.py").write_text("", encoding="utf-8")
        (app / "scripts" / "run_pilot_service.py").write_text(
            "# launcher\n", encoding="utf-8"
        )
        (app / "config" / "agents.pilot.example.json").write_text(
            json.dumps(self.agent_policy, sort_keys=True), encoding="utf-8"
        )
        (legacy / "venv" / "pyvenv.cfg").write_text("home=test\n", encoding="utf-8")
        os.symlink(sys.executable, legacy / "venv" / "bin" / "python")
        self._write_identity(legacy / "app" / "BUILD.json", self.identity)
        if marker:
            self._write_identity(legacy / "INSTALLATION.json", self.identity)
        return legacy

    def _adopt(self):
        return self.manager.adopt_current(self._legacy(), principal=self.principal)

    @staticmethod
    def _compatible_policy(registry):
        report = Mock()
        report.compatible = True
        report.to_dict.return_value = {
            "compatible": True,
            "release_policy_path": "/release/agents.json",
            "runtime_policy_path": "/runtime/agents.json",
            "agents": [],
            "issues": [],
        }
        return report, registry

    def _prepare_validate(self, revision=REVISION_B):
        release = self.manager.prepare(revision, principal=self.principal)
        result = self.manager.validate(release.release_id, revision, principal=self.principal)
        self.assertEqual(result["status"], "PASS")
        return release

    def test_prepare_preserves_shared_state_config_identity_and_attempt_history(self):
        deployment_before = self.state.deployment()
        config_before = (self.config / "virtuoso.env").read_bytes()
        history_before = self.history.read_bytes()
        record = self.manager.prepare(REVISION_B, principal=self.principal)
        self.assertEqual(record.compatibility_status, ReleaseCompatibilityStatus.PENDING)
        self.assertEqual(self.state.deployment(), deployment_before)
        self.assertEqual((self.config / "virtuoso.env").read_bytes(), config_before)
        self.assertEqual(self.history.read_bytes(), history_before)
        self.assertFalse(self.pointer.exists())
        self.assertTrue((Path(record.prefix) / "venv" / "pyvenv.cfg").stat().st_mode & stat.S_IRGRP)

    def test_read_only_host_verification_correlates_release_without_mutation(self):
        adopted = self._adopt()
        active = Path(adopted.active_prefix)
        (active / "app" / "scripts" / "run_pilot_service.py").write_text(
            "import subprocess\n"
            "subprocess.Popen([], cwd='.', shell=False)\n",
            encoding="utf-8",
        )
        unit = self.root / "virtuoso.service"
        unit.write_text(
            "Environment=HOME=/var/lib/virtuoso/service-home\n"
            f"Environment=PATH={self.agent_runtime.resolve()}/bin:/usr/bin\n"
            "KillMode=mixed\n",
            encoding="utf-8",
        )
        validation_config = self.config / "validation.json"
        validation_config.write_text(
            json.dumps({"profiles": {"default": {"checks": []}}}),
            encoding="utf-8",
        )
        settings = SimpleNamespace(
            projects_root=self.projects,
            agent_config=self.config / "agents.json",
            validation_config=validation_config,
            remote_delivery_enabled=False,
            github_pr_enabled=False,
            web_host="127.0.0.1",
            web_port=8000,
        )
        passed = PilotCheck("configuration", PilotCheckStatus.PASS, "pass", {})
        registry = Mock()
        registry.definitions.return_value = [
            SimpleNamespace(
                key="antigravity",
                enabled=False,
                capabilities=(),
                runtime_requirements=(),
            )
        ]
        snapshots = {
            "deployment": self.state.deployment_path.read_bytes(),
            "history": self.history.read_bytes(),
            "config": (self.config / "virtuoso.env").read_bytes(),
            "release_pointer": self.manager.store.pointer_path.read_bytes(),
        }

        with patch(
            "virtuoso.pilot_host_verification.validate_pilot_configuration",
            return_value=ConfigValidationReport.create("now", [passed]),
        ), patch(
            "virtuoso.pilot_host_verification.inspect_agent_policy_compatibility",
            return_value=self._compatible_policy(registry),
        ), patch(
            "virtuoso.pilot_host_verification._matching_processes",
            return_value=set(),
        ), patch(
            "virtuoso.pilot_host_verification._is_supervisor_process",
            return_value=False,
        ):
            report = verify_pilot_host(
                settings,
                current_pointer=self.pointer,
                releases_root=self.releases,
                agent_runtime_root=self.agent_runtime,
                systemd_unit=unit,
                service_user=self.service_user,
                service_group=self.service_group,
                service_probe=lambda _unit: {
                    "state": "inactive", "sub_state": "dead", "result": "success",
                    "main_pid": 0, "control_group": None, "pids": [],
                },
            )

        failures = [item.name for item in report.checks if item.status == PilotCheckStatus.FAIL]
        self.assertEqual(failures, [])
        self.assertEqual(report.status, PilotCheckStatus.WARN)
        validation_evidence = next(
            item for item in report.checks
            if item.name == "mutation_validation_evidence"
        )
        self.assertEqual(validation_evidence.status, PilotCheckStatus.WARN)
        self.assertEqual(validation_evidence.details["executable_check_count"], 0)
        self.assertFalse(validation_evidence.details["configuration_mutated"])
        agent_runtime = next(
            item for item in report.checks if item.name == "agent_runtime"
        )
        self.assertEqual(agent_runtime.status, PilotCheckStatus.PASS)
        self.assertEqual(
            agent_runtime.details["agents"],
            [
                {
                    "key": "antigravity",
                    "enabled": False,
                    "version": None,
                    "available": False,
                    "capabilities": [],
                    "mutation_ready": False,
                    "runtime_count": 0,
                    "reason": "disabled by agent policy",
                }
            ],
        )
        registry.inspect.assert_not_called()
        self.assertEqual(self.state.deployment_path.read_bytes(), snapshots["deployment"])
        self.assertEqual(self.history.read_bytes(), snapshots["history"])
        self.assertEqual((self.config / "virtuoso.env").read_bytes(), snapshots["config"])
        self.assertEqual(
            self.manager.store.pointer_path.read_bytes(), snapshots["release_pointer"]
        )

    def test_host_verifier_fails_exact_incident_against_active_release(self):
        adopted = self._adopt()
        active = Path(adopted.active_prefix)
        runtime = json.loads(
            (self.config / "agents.json").read_text(encoding="utf-8")
        )
        runtime["agents"]["claude-code"]["fallback"] = ["antigravity"]
        runtime["agents"]["antigravity"].update({
            "enabled": True,
            "capabilities": ["code.modify", "test.write"],
        })
        (self.config / "agents.json").write_text(
            json.dumps(runtime, sort_keys=True), encoding="utf-8"
        )
        unit = self.root / "virtuoso.service"
        unit.write_text(
            "Environment=HOME=/var/lib/virtuoso/service-home\n"
            f"Environment=PATH={self.agent_runtime.resolve()}/bin:/usr/bin\n"
            "KillMode=mixed\n",
            encoding="utf-8",
        )
        settings = SimpleNamespace(
            repository_root=active / "app",
            projects_root=self.projects,
            agent_config=self.config / "agents.json",
            validation_config=None,
            remote_delivery_enabled=False,
            github_pr_enabled=False,
            web_host="127.0.0.1",
            web_port=8000,
        )
        passed = PilotCheck("configuration", PilotCheckStatus.PASS, "pass", {})

        with patch(
            "virtuoso.pilot_host_verification.validate_pilot_configuration",
            return_value=ConfigValidationReport.create("now", [passed]),
        ), patch(
            "virtuoso.pilot_host_verification._matching_processes",
            return_value=set(),
        ), patch(
            "virtuoso.pilot_host_verification._is_supervisor_process",
            return_value=False,
        ):
            report = verify_pilot_host(
                settings,
                current_pointer=self.pointer,
                releases_root=self.releases,
                agent_runtime_root=self.agent_runtime,
                systemd_unit=unit,
                service_user=self.service_user,
                service_group=self.service_group,
                service_probe=lambda _unit: {
                    "state": "inactive", "sub_state": "dead",
                    "result": "success", "main_pid": 0,
                    "control_group": None, "pids": [],
                },
            )

        policy = next(
            item for item in report.checks
            if item.name == "agent_policy_compatibility"
        )
        self.assertEqual(policy.status, PilotCheckStatus.FAIL)
        self.assertEqual(
            policy.details["active_release_id"], adopted.active_release_id
        )
        self.assertEqual(
            policy.details["runtime_policy_path"],
            str((self.config / "agents.json").resolve()),
        )
        self.assertTrue(policy.details["release_identity_tied"])
        self.assertIn(
            "agent_enabled_expansion",
            {item["code"] for item in policy.details["issues"]},
        )
        agent_runtime = next(
            item for item in report.checks if item.name == "agent_runtime"
        )
        antigravity = next(
            item for item in agent_runtime.details["agents"]
            if item["key"] == "antigravity"
        )
        self.assertEqual(agent_runtime.status, PilotCheckStatus.FAIL)
        self.assertTrue(antigravity["enabled"])
        self.assertFalse(antigravity["mutation_ready"])
        self.assertIn("incompatible", antigravity["reason"])

    def test_prepare_validate_activate_start_then_verify_release_status_passes(self):
        validation_config = self.config / "validation.json"
        validation_config.write_text(
            json.dumps({
                "profiles": {"default": {
                    "allow_no_checks": False,
                    "checks": [{
                        "name": "python-unittest-discovery",
                        "command": [
                            sys.executable, "-m", "unittest", "discover"
                        ],
                        "timeout_seconds": 120,
                        "required": True,
                        "working_directory": "task_workspace",
                        "env": {
                            "PYTHONDONTWRITEBYTECODE": "1",
                            "PYTHONNOUSERSITE": "1",
                        },
                    }],
                }},
            }),
            encoding="utf-8",
        )
        self._adopt()
        release = self._prepare_validate()
        pointer = self.manager.activate(
            release.release_id, REVISION_B, principal=self.principal
        )
        self.service_state = "active"
        unit = self.root / "virtuoso.service"
        unit.write_text(
            "Environment=HOME=/var/lib/virtuoso/service-home\n"
            f"Environment=PATH={self.agent_runtime.resolve()}/bin:/usr/bin\n"
            "KillMode=mixed\n",
            encoding="utf-8",
        )
        settings = SimpleNamespace(
            projects_root=self.projects,
            agent_config=self.config / "agents.json",
            validation_config=validation_config,
            remote_delivery_enabled=False,
            github_pr_enabled=False,
            web_host="127.0.0.1",
            web_port=8000,
        )
        passed = PilotCheck("configuration", PilotCheckStatus.PASS, "pass", {})
        registry = Mock()
        registry.definitions.return_value = []

        with patch(
            "virtuoso.pilot_host_verification.validate_pilot_configuration",
            return_value=ConfigValidationReport.create("now", [passed]),
        ), patch(
            "virtuoso.pilot_host_verification.inspect_agent_policy_compatibility",
            return_value=self._compatible_policy(registry),
        ):
            report = verify_pilot_host(
                settings,
                current_pointer=self.pointer,
                releases_root=self.releases,
                agent_runtime_root=self.agent_runtime,
                systemd_unit=unit,
                service_user=self.service_user,
                service_group=self.service_group,
                service_probe=lambda _unit: {
                    "state": "active", "sub_state": "running", "result": "success",
                    "main_pid": 0, "control_group": None, "pids": [],
                },
                http_probe=lambda _url: {"ok": True, "status": 200},
            )

        release_status = next(
            item for item in report.checks if item.name == "release_status"
        )
        validation_status = next(
            item for item in report.checks
            if item.name == "mutation_validation_evidence"
        )
        self.assertEqual(pointer.active_release_id, release.release_id)
        self.assertEqual(release_status.status, PilotCheckStatus.PASS)
        self.assertIsNone(release_status.details["pointer_issue"])
        self.assertEqual(release_status.details["release_issue_count"], 0)
        self.assertEqual(validation_status.status, PilotCheckStatus.PASS)
        metadata = [
            self.manager.store.pointer_path,
            *self.manager.store.releases_root.glob("release_*.json"),
            *self.manager.store.operations_root.glob("operation_*/*.json"),
        ]
        self.assertTrue(metadata)
        self.assertTrue(
            all(stat.S_IMODE(path.stat().st_mode) == 0o640 for path in metadata)
        )
        self.assertTrue(all(path.stat().st_gid == os.getgid() for path in metadata))

    def test_prepare_repairs_legacy_metadata_modes_without_rewriting_history(self):
        self._adopt()
        legacy_metadata = [
            self.manager.store.pointer_path,
            *self.manager.store.releases_root.glob("release_*.json"),
            *self.manager.store.operations_root.glob("operation_*/*.json"),
        ]
        snapshots = {path: path.read_bytes() for path in legacy_metadata}
        for path in legacy_metadata:
            path.chmod(0o600)

        self.manager.prepare(REVISION_B, principal=self.principal)

        for path, content in snapshots.items():
            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)

    def test_verifier_reports_pointer_read_failure_separately_from_release_records(self):
        self._adopt()
        pointer_path = self.manager.store.pointer_path
        pointer_path.chmod(0)
        settings = SimpleNamespace(
            projects_root=self.projects,
            agent_config=self.config / "agents.json",
            validation_config=None,
            remote_delivery_enabled=False,
            github_pr_enabled=False,
            web_host="127.0.0.1",
            web_port=8000,
        )
        unit = self.root / "unit"
        unit.write_text("", encoding="utf-8")
        passed = PilotCheck("configuration", PilotCheckStatus.PASS, "pass", {})
        registry = Mock()
        registry.definitions.return_value = []
        try:
            with patch(
                "virtuoso.pilot_host_verification.validate_pilot_configuration",
                return_value=ConfigValidationReport.create("now", [passed]),
            ), patch(
                "virtuoso.pilot_host_verification.inspect_agent_policy_compatibility",
                return_value=self._compatible_policy(registry),
            ):
                report = verify_pilot_host(
                    settings,
                    current_pointer=self.pointer,
                    releases_root=self.releases,
                    agent_runtime_root=self.agent_runtime,
                    systemd_unit=unit,
                    service_user=self.service_user,
                    service_group=self.service_group,
                    service_probe=lambda _unit: {
                        "state": "inactive", "result": "success", "pids": []
                    },
                )
        finally:
            pointer_path.chmod(0o640)
        release_status = next(
            item for item in report.checks if item.name == "release_status"
        )
        self.assertEqual(release_status.status, PilotCheckStatus.FAIL)
        self.assertIsNotNone(release_status.details["pointer_issue"])
        self.assertEqual(release_status.details["release_issue_count"], 0)

    def test_prepare_failure_leaves_no_release_or_partial_directory(self):
        def fail_builder(*args):
            (args[0] / "partial").write_text("partial", encoding="utf-8")
            raise PilotReleaseError("build_failed")
        manager = self._manager(release_builder=fail_builder)
        with self.assertRaisesRegex(PilotReleaseError, "build_failed"):
            manager.prepare(REVISION_B, principal=self.principal)
        self.assertFalse((self.releases / REVISION_B).exists())
        self.assertEqual(list(self.releases.glob(".*.incomplete.*")), [])

    def test_clean_installer_still_refuses_orphan_deployment_identity(self):
        prefix = self.root / "clean-prefix"
        projects = self.root / "orphan-projects"
        (projects / ".virtuoso" / "pilot").mkdir(parents=True)
        (projects / ".virtuoso" / "pilot" / "deployment.json").write_text(
            "{}\n", encoding="utf-8"
        )
        result = subprocess.run(
            (
                "bash", str(ROOT / "scripts" / "install_pilot.sh"),
                "--prefix", str(prefix), "--projects-root", str(projects),
                "--config-dir", str(self.root / "orphan-config"),
                "--agent-runtime-root", str(self.root / "orphan-agents"),
            ),
            check=False, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("deployment identity exists without an installed prefix", result.stderr)
        self.assertFalse(prefix.exists())

    def test_validation_checks_release_runtime_and_rejects_invalid_schema(self):
        record = self._prepare_validate()
        stored = self.manager.store.get_release(record.release_id)
        self.assertEqual(stored.compatibility_status, ReleaseCompatibilityStatus.PASS)
        bad = self.manager.prepare("3" * 40, principal=self.principal)
        raw = json.loads((Path(bad.prefix) / "app" / "BUILD.json").read_text())
        raw["architecture_version"] = 23
        (Path(bad.prefix) / "app" / "BUILD.json").write_text(json.dumps(raw))
        with self.assertRaises(PilotReleaseError):
            self.manager.validate(bad.release_id, bad.revision, principal=self.principal)

    def test_release_validation_rejects_exact_stale_runtime_agent_policy(self):
        record = self.manager.prepare(REVISION_B, principal=self.principal)
        runtime = json.loads(
            (self.config / "agents.json").read_text(encoding="utf-8")
        )
        runtime["agents"]["claude-code"]["fallback"] = ["antigravity"]
        runtime["agents"]["antigravity"].update({
            "enabled": True,
            "capabilities": ["code.modify", "test.write"],
        })
        (self.config / "agents.json").write_text(
            json.dumps(runtime, sort_keys=True), encoding="utf-8"
        )

        with self.assertRaisesRegex(
            PilotReleaseError,
            "release_agent_policy_incompatible",
        ):
            self.manager.validate(
                record.release_id, record.revision, principal=self.principal
            )

        rejected = self.manager.store.get_release(record.release_id)
        self.assertEqual(
            rejected.compatibility_status, ReleaseCompatibilityStatus.FAIL
        )
        invoked = "\n".join(" ".join(item) for item in self.runner_calls)
        self.assertNotIn("pilot_preflight.py", invoked)

    def test_previous_release_validator_remains_usable_under_manager_policy_gate(self):
        def runner(argv, **kwargs):
            if "validate_pilot_config.py" in " ".join(map(str, argv)):
                return self._json_result(
                    argv, {"status": "PASS", "checks": []}
                )
            return self._runner(argv, **kwargs)

        manager = self._manager(command_runner=runner)
        record = manager.prepare(REVISION_B, principal=self.principal)

        result = manager.validate(
            record.release_id, record.revision, principal=self.principal
        )
        self.assertEqual(result["status"], "PASS")
        self.assertIn("agent_policy_compatibility", result["checks"])
        self.assertEqual(
            manager.store.get_release(record.release_id).compatibility_status,
            ReleaseCompatibilityStatus.PASS,
        )

    def test_config_fingerprint_tracks_runtime_files_not_release_policy(self):
        original = self.manager._config_fingerprint()
        (self.config / "operator-note.json").write_text(
            '{"operator": true}\n', encoding="utf-8"
        )
        changed = self.manager._config_fingerprint()

        self.assertNotEqual(original, changed)
        release = self.manager.prepare(REVISION_B, principal=self.principal)
        self.assertEqual(release.config_fingerprint, changed)

    def test_validation_is_release_local_source_independent_and_read_only(self):
        adopted = self._adopt()
        record = self.manager.prepare(REVISION_B, principal=self.principal)
        prefix = Path(record.prefix)
        source = self.source
        pointer_before = os.readlink(self.pointer)
        pointer_record_before = self.manager.store.pointer_path.read_bytes()
        deployment_before = self.state.deployment_path.read_bytes()
        config_before = (self.config / "virtuoso.env").read_bytes()
        history_before = self.history.read_bytes()
        self.runner_calls.clear()
        self.runner_call_details.clear()
        os.chmod(source, 0)
        try:
            result = self.manager.validate(
                record.release_id, record.revision, principal=self.principal
            )
        finally:
            os.chmod(source, 0o700)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(
            result["checks"],
            [
                "build_identity", "venv_permissions", "python_runtime",
                "application_import", "configuration",
                "agent_policy_compatibility", "agent_runtime", "remote_disabled",
                "record_readability", "policy_readability", "launcher_contract",
            ],
        )
        expected_python = str(prefix / "venv" / "bin" / "python")
        scripts = []
        for argv, kwargs in self.runner_call_details:
            self.assertIn(expected_python, argv)
            self.assertEqual(Path(kwargs["cwd"]), prefix / "app")
            environment = kwargs.get("env")
            self.assertIsNotNone(environment)
            self.assertNotIn("PYTHONPATH", environment)
            self.assertEqual(environment["HOME"], str(self.projects.parent / "service-home"))
            scripts.extend(value for value in argv if value.endswith(".py"))
            self.assertNotIn(str(source), " ".join(argv))
            self.assertNotIn("/home/", " ".join(argv))
        self.assertIn(str(prefix / "app" / "scripts" / "probe_pilot_release.py"), scripts)
        self.assertTrue(all(value.startswith(str(prefix / "app")) for value in scripts))
        self.assertEqual(os.readlink(self.pointer), pointer_before)
        self.assertEqual(self.manager.store.pointer_path.read_bytes(), pointer_record_before)
        self.assertEqual(self.state.deployment_path.read_bytes(), deployment_before)
        self.assertEqual((self.config / "virtuoso.env").read_bytes(), config_before)
        self.assertEqual(self.history.read_bytes(), history_before)
        self.assertEqual(self.manager.store.pointer().active_release_id, adopted.active_release_id)

    def test_missing_release_local_probe_fails_closed_without_pointer_change(self):
        adopted = self._adopt()
        record = self.manager.prepare(REVISION_B, principal=self.principal)
        prefix = Path(record.prefix)
        (prefix / "app" / "scripts" / "probe_pilot_release.py").unlink()
        pointer_before = os.readlink(self.pointer)
        with self.assertRaisesRegex(PilotReleaseError, "probe_missing"):
            self.manager.validate(record.release_id, record.revision, principal=self.principal)
        self.assertEqual(os.readlink(self.pointer), pointer_before)
        self.assertEqual(self.manager.store.pointer().active_release_id, adopted.active_release_id)
        failed = self.manager.store.get_release(record.release_id)
        self.assertEqual(failed.compatibility_status, ReleaseCompatibilityStatus.FAIL)

    def test_activation_requires_all_controls_and_validation(self):
        self._adopt()
        record = self.manager.prepare(REVISION_B, principal=self.principal)
        with self.assertRaisesRegex(PilotReleaseError, "validation_required"):
            self.manager.activate(record.release_id, record.revision, principal=self.principal)
        self.manager.validate(record.release_id, record.revision, principal=self.principal)
        self.state.write_maintenance(MaintenanceState(
            1, False, "now", "operator:local", "off", "event-off"
        ))
        with self.assertRaisesRegex(PilotReleaseError, "maintenance"):
            self.manager.activate(record.release_id, record.revision, principal=self.principal)
        self.state.write_maintenance(MaintenanceState(
            1, True, "now", "operator:local", "on", "event-on"
        ))
        self.service_state = "active"
        with self.assertRaisesRegex(PilotReleaseError, "service_stopped"):
            self.manager.activate(record.release_id, record.revision, principal=self.principal)
        self.service_state = "inactive"
        self.state.latest_verification_path.unlink()
        with self.assertRaisesRegex(PilotReleaseError, "verified_backup"):
            self.manager.activate(record.release_id, record.revision, principal=self.principal)

    def test_atomic_activation_preserves_previous_release_and_project_history(self):
        first = self._adopt()
        release = self._prepare_validate()
        before = self.history.read_bytes()
        pointer = self.manager.activate(release.release_id, release.revision, principal=self.principal)
        self.assertEqual(Path(os.readlink(self.pointer)), Path(release.prefix))
        self.assertEqual(pointer.previous_release_id, first.active_release_id)
        self.assertEqual(self.manager.store.get_release(first.active_release_id).status.value, "superseded")
        self.assertEqual(self.history.read_bytes(), before)

    def test_activation_crash_reconciles_exact_pointer_without_duplicate_switch(self):
        self._adopt()
        release = self._prepare_validate()
        crashing = self._manager(activation_hook=lambda point: (_ for _ in ()).throw(RuntimeError(point)))
        with self.assertRaisesRegex(RuntimeError, "pointer_switched"):
            crashing.activate(release.release_id, release.revision, principal=self.principal)
        operations, _ = self.manager.store.operations()
        started = [item for item in operations if item.status == "started"]
        self.assertEqual(len(started), 1)
        pointer = self.manager.reconcile(started[0].operation_id, principal=self.principal)
        self.assertEqual(pointer.active_release_id, release.release_id)

    def test_rollback_is_explicit_and_never_reverts_project_state(self):
        first = self._adopt()
        release = self._prepare_validate()
        self.manager.activate(release.release_id, release.revision, principal=self.principal)
        before = self.history.read_bytes()
        plan = self.manager.rollback_plan(first.active_release_id, REVISION_A, principal=self.principal)
        self.assertEqual(plan["status"], "eligible")
        self.manager.activate(first.active_release_id, REVISION_A, principal=self.principal, rollback=True)
        self.assertEqual(self.history.read_bytes(), before)
        self.assertEqual(Path(os.readlink(self.pointer)), self.releases / REVISION_A)

    def test_adopt_current_rejects_ambiguous_identity(self):
        legacy = self._legacy()
        raw = json.loads((legacy / "app" / "BUILD.json").read_text())
        raw["deployment_id"] = "deployment-other"
        (legacy / "app" / "BUILD.json").write_text(json.dumps(raw))
        with self.assertRaisesRegex(PilotReleaseError, "ambiguous"):
            self.manager.adopt_current(legacy, principal=self.principal)
        self.assertFalse(self.pointer.exists())

    def test_marker_era_valid_install_adopts_strictly(self):
        legacy = self._legacy(marker=True)
        pointer = self.manager.adopt_current(legacy, principal=self.principal)
        record = self.manager.store.get_release(pointer.active_release_id)
        self.assertEqual(
            record.compatibility_reason,
            "explicitly adopted verified marker-era release",
        )
        self.assertTrue((legacy / "INSTALLATION.json").is_file())

    def test_verified_pre_marker_install_adopts_without_rewriting_evidence(self):
        legacy = self._legacy(marker=False)
        deployment_before = self.state.deployment_path.read_bytes()
        history_before = self.history.read_bytes()
        build_before = (legacy / "app" / "BUILD.json").read_bytes()
        pointer = self.manager.adopt_current(legacy, principal=self.principal)
        record = self.manager.store.get_release(pointer.active_release_id)
        self.assertEqual(
            record.compatibility_reason,
            "explicitly adopted verified pre-marker legacy release",
        )
        self.assertEqual(self.state.deployment_path.read_bytes(), deployment_before)
        self.assertEqual(self.history.read_bytes(), history_before)
        self.assertEqual((legacy / "app" / "BUILD.json").read_bytes(), build_before)
        self.assertTrue(legacy.is_dir())
        self.assertFalse((legacy / "INSTALLATION.json").exists())
        self.assertEqual(self.runner_calls, [])

    def test_pre_marker_missing_or_mismatched_build_fails_closed(self):
        legacy = self._legacy(marker=False)
        (legacy / "app" / "BUILD.json").unlink()
        with self.assertRaisesRegex(PilotReleaseError, "build_identity_missing"):
            self.manager.adopt_current(legacy, principal=self.principal)
        self.assertFalse(self.pointer.exists())

        shutil.rmtree(legacy)
        legacy = self._legacy(marker=False)
        raw = json.loads((legacy / "app" / "BUILD.json").read_text())
        raw["build_revision"] = REVISION_B
        (legacy / "app" / "BUILD.json").write_text(json.dumps(raw))
        with self.assertRaisesRegex(PilotReleaseError, "identity_ambiguous"):
            self.manager.adopt_current(legacy, principal=self.principal)

    def test_present_corrupt_or_mismatched_marker_never_falls_back(self):
        legacy = self._legacy(marker=True)
        (legacy / "INSTALLATION.json").write_text("not-json", encoding="utf-8")
        with self.assertRaises(PilotReleaseError):
            self.manager.adopt_current(legacy, principal=self.principal)

        shutil.rmtree(legacy)
        legacy = self._legacy(marker=True)
        raw = json.loads((legacy / "INSTALLATION.json").read_text())
        raw["build_revision"] = REVISION_B
        (legacy / "INSTALLATION.json").write_text(json.dumps(raw))
        with self.assertRaisesRegex(PilotReleaseError, "identity_ambiguous"):
            self.manager.adopt_current(legacy, principal=self.principal)

    def test_pre_marker_shape_pointer_and_metadata_ambiguity_fail_closed(self):
        legacy = self._legacy(marker=False)
        (legacy / "app" / "server.py").unlink()
        with self.assertRaisesRegex(PilotReleaseError, "shape_invalid"):
            self.manager.adopt_current(legacy, principal=self.principal)

        shutil.rmtree(legacy)
        legacy = self._legacy(marker=False)
        other = self.root / "other-release"
        other.mkdir()
        os.symlink(other, self.pointer)
        with self.assertRaisesRegex(PilotReleaseError, "pointer_ambiguous"):
            self.manager.adopt_current(legacy, principal=self.principal)
        self.pointer.unlink()

        marker_legacy = self.root / "marker-legacy"
        shutil.copytree(legacy, marker_legacy, symlinks=True)
        self.manager.prepare(REVISION_B, principal=self.principal)
        with self.assertRaisesRegex(PilotReleaseError, "metadata_ambiguous"):
            self.manager.adopt_current(marker_legacy, principal=self.principal)

    def test_pre_marker_adoption_retains_all_runtime_gates(self):
        legacy = self._legacy(marker=False)
        self.state.write_maintenance(MaintenanceState(
            1, False, "now", "operator:local", "off", "event-off"
        ))
        with self.assertRaisesRegex(PilotReleaseError, "maintenance"):
            self.manager.adopt_current(legacy, principal=self.principal)
        self.state.write_maintenance(MaintenanceState(
            1, True, "now", "operator:local", "on", "event-on"
        ))
        self.service_state = "active"
        with self.assertRaisesRegex(PilotReleaseError, "service_stopped"):
            self.manager.adopt_current(legacy, principal=self.principal)
        self.service_state = "inactive"
        self.state.latest_verification_path.unlink()
        with self.assertRaisesRegex(PilotReleaseError, "verified_backup"):
            self.manager.adopt_current(legacy, principal=self.principal)
        self.assertFalse(self.pointer.exists())
        self.assertEqual(self.runner_calls, [])

    def test_systemd_and_clean_install_use_pointer_and_keep_remote_disabled(self):
        unit = (ROOT / "deploy" / "systemd" / "virtuoso.service").read_text()
        installer = (ROOT / "scripts" / "install_pilot.sh").read_text()
        template = (ROOT / "config" / "pilot.env.example").read_text()
        self.assertIn("/opt/virtuoso-current", unit)
        self.assertIn("--current-pointer", installer)
        self.assertIn("VIRTUOSO_REPOSITORY_ROOT=/opt/virtuoso-current/app", template)
        self.assertIn("VIRTUOSO_REMOTE_DELIVERY_ENABLED=false", template)
        self.assertIn("VIRTUOSO_GITHUB_PR_ENABLED=false", template)
        self.assertIn("deployment identity exists without an installed prefix", installer)


if __name__ == "__main__":
    unittest.main()
