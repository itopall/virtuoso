import copy
import grp
import hashlib
import json
import os
import pwd
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from virtuoso.agents.policy import plan_safe_agent_policy_narrowing
from virtuoso.agents.registry import AgentRegistry
from virtuoso.core.authorization import Principal, development_authorization
from virtuoso.core.pilot import BackupVerificationRecord, DeploymentIdentity, MaintenanceState
from virtuoso.core.pilot_release import (
    PilotReleasePointer,
    PilotReleaseRecord,
    PilotReleaseStatus,
    ReleaseCompatibilityStatus,
)
from virtuoso.pilot_deployment import (
    AgentConfigMigrator,
    DeploymentMaintenanceController,
    PilotDeploymentError,
    PilotDeploymentOrchestrator,
    SystemdServiceController,
)
from virtuoso.release_operations import PilotReleaseError, PilotReleaseManager, run_command
from virtuoso.storage.pilot_deployment_store import PilotDeploymentStore
from virtuoso.storage.pilot_store import PilotStateStore
from virtuoso.storage.runtime import RuntimeStore


ROOT = Path(__file__).resolve().parents[1]
REVISION_A = "a" * 40
REVISION_B = "b" * 40


def git(*argv):
    return subprocess.run(
        ["git", *map(str, argv)], check=True, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


class FakeService:
    def __init__(self):
        self.current = "active"
        self.calls = []
        self.fail_stop = False
        self.fail_start_count = 0

    def state(self):
        return self.current

    def stop(self):
        self.calls.append("stop")
        if self.fail_stop:
            raise PilotDeploymentError("injected_stop_failure")
        self.current = "inactive"

    def start(self):
        self.calls.append("start")
        if self.fail_start_count:
            self.fail_start_count -= 1
            raise PilotDeploymentError("injected_start_failure")
        self.current = "active"


class HostProbe:
    def __init__(self, *statuses):
        self.statuses = list(statuses or ("PASS",))
        self.calls = 0

    def __call__(self):
        self.calls += 1
        value = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {"status": value, "checks": []}


class PilotDeployOrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.config = self.root / "config"
        self.releases = self.root / "releases"
        self.source = self.root / "source"
        self.agent_runtime = self.root / "agent-runtime"
        self.current = self.root / "current"
        for path in (
            self.projects, self.config, self.releases, self.source,
            self.agent_runtime,
        ):
            path.mkdir()
        self.target_policy = json.loads(
            (ROOT / "config" / "agents.pilot.example.json").read_text(encoding="utf-8")
        )
        self.old_policy = copy.deepcopy(self.target_policy)
        self.old_policy["agents"]["claude-code"]["fallback"] = ["antigravity"]
        anti = self.old_policy["agents"]["antigravity"]
        anti["enabled"] = True
        anti["capabilities"] = [
            "code.generate", "code.modify", "code.debug", "test.write", "shell.execute"
        ]
        self.runtime_policy = copy.deepcopy(self.old_policy)
        self.agent_config = self.config / "agents.json"
        self.agent_config.write_text(
            json.dumps(self.runtime_policy, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.chmod(self.agent_config, 0o640)
        (self.config / "virtuoso.env").write_text(
            f"VIRTUOSO_AGENT_CONFIG={self.agent_config}\n"
            "VIRTUOSO_REMOTE_DELIVERY_ENABLED=false\n"
            "VIRTUOSO_GITHUB_PR_ENABLED=false\n",
            encoding="utf-8",
        )
        self.state = PilotStateStore(self.projects)
        self.identity = DeploymentIdentity(
            1, "deployment-test", "24.0-pilot", REVISION_A, 24,
            "2026-08-28T00:00:00+00:00",
        )
        self.state.write_deployment(self.identity)
        self.state.write_maintenance(MaintenanceState(
            1, False, "2026-08-28T00:00:00+00:00", "operator:local",
            "normal operation", "event-maintenance-initial",
        ))
        self.state.record_verification(BackupVerificationRecord(
            1, "backup-test", "2026-08-28T00:00:00+00:00", None,
            "verified", "sha256:" + "c" * 64, "event-backup-test",
        ))
        self.project = self.projects / "pilot-project"
        self.project.mkdir()
        git("init", "-b", "main", self.project)
        git("-C", self.project, "config", "user.email", "pilot@example.invalid")
        git("-C", self.project, "config", "user.name", "Pilot Test")
        (self.project / "README.md").write_text("pilot\n", encoding="utf-8")
        git("-C", self.project, "add", "README.md")
        git("-C", self.project, "commit", "-m", "initial")
        self.service = FakeService()
        self.runner_calls = []
        self.service_user = pwd.getpwuid(os.getuid()).pw_name
        self.service_group = grp.getgrgid(os.getgid()).gr_name
        self.principal = Principal.local_operator()
        self.authorization = development_authorization()
        self.manager = PilotReleaseManager(
            projects_root=self.projects,
            config_dir=self.config,
            releases_root=self.releases,
            current_pointer=self.current,
            source_root=self.source,
            agent_runtime_root=self.agent_runtime,
            service_user=self.service_user,
            service_group=self.service_group,
            authorization=self.authorization,
            command_runner=self._runner,
            service_state_probe=self.service.state,
            revision_resolver=self._resolve,
            release_builder=self._builder,
        )
        self.manager.revision_agent_policy = lambda revision: copy.deepcopy(self.target_policy)
        self._install_active_release()
        self.host = HostProbe("PASS")
        self.orchestrator = self._orchestrator()

    def tearDown(self):
        self.temporary.cleanup()

    def _resolve(self, revision):
        if revision not in {REVISION_A, REVISION_B}:
            raise PilotReleaseError("unknown_revision")
        return revision

    def _runner(self, argv, **kwargs):
        self.runner_calls.append((tuple(map(str, argv)), dict(kwargs)))
        joined = " ".join(map(str, argv))
        if "validate_pilot_config.py" in joined:
            payload = {
                "status": "PASS",
                "checks": [{"name": "agent_policy_compatibility", "status": "PASS"}],
            }
        elif "pilot_preflight.py" in joined:
            payload = {
                "status": "PASS",
                "checks": [{"name": "remote_disabled_first", "status": "PASS"}],
            }
        elif "probe_pilot_release.py" in joined:
            payload = {"status": "PASS"}
        else:
            return subprocess.CompletedProcess(argv, 0, "Python test\n", "")
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    def _write_identity(self, path, revision):
        identity = DeploymentIdentity(
            1, self.identity.deployment_id, self.identity.application_version,
            revision, 24, "2026-08-28T00:00:00+00:00",
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(identity.to_dict()), encoding="utf-8")

    def _build_shape(self, root, revision, policy):
        app = root / "app"
        venv = root / "venv"
        (app / "config").mkdir(parents=True)
        (app / "scripts").mkdir()
        (app / "virtuoso").mkdir()
        (app / "virtuoso" / "__init__.py").write_text("", encoding="utf-8")
        for name in (
            "validate_pilot_config.py", "pilot_preflight.py",
            "probe_pilot_release.py", "run_pilot_service.py",
        ):
            (app / "scripts" / name).write_text("# test\n", encoding="utf-8")
        (app / "config" / "agents.pilot.example.json").write_text(
            json.dumps(policy, sort_keys=True), encoding="utf-8"
        )
        (venv / "bin").mkdir(parents=True)
        (venv / "lib" / "site-packages").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("home=test\n", encoding="utf-8")
        os.chmod(venv / "pyvenv.cfg", 0o640)
        os.chown(venv / "pyvenv.cfg", os.getuid(), os.getgid())
        os.symlink(sys.executable, venv / "bin" / "python")
        self._write_identity(app / "BUILD.json", revision)
        self._write_identity(root / "INSTALLATION.json", revision)

    def _builder(self, staging, final, revision, deployment):
        self._build_shape(staging, revision, self.target_policy)

    def _install_active_release(self):
        prefix = self.releases / REVISION_A
        prefix.mkdir()
        self._build_shape(prefix, REVISION_A, self.old_policy)
        fingerprint = self.manager._config_fingerprint()
        active = PilotReleaseRecord(
            1, f"release_{REVISION_A}", REVISION_A, str(prefix),
            "2026-08-28T00:00:00+00:00", "operator:local", "24.0-pilot", 24,
            ReleaseCompatibilityStatus.PASS, "compatibility validation passed",
            fingerprint, None, "2026-08-28T00:01:00+00:00", PilotReleaseStatus.ACTIVE,
        )
        self.manager.store.write_release(active)
        pointer = PilotReleasePointer(
            1, active.release_id, REVISION_A, str(prefix), None,
            "2026-08-28T00:01:00+00:00", "event-active-a",
        )
        self.manager.store.write_pointer(pointer)
        os.symlink(prefix, self.current)

    def _orchestrator(self, *, host=None, maintenance=None):
        return PilotDeploymentOrchestrator(
            manager=self.manager,
            principal=self.principal,
            runtime_agent_config=self.agent_config,
            service=self.service,
            maintenance=maintenance or DeploymentMaintenanceController(
                projects_root=self.projects,
                authorization=self.authorization,
                reader_group=self.service_group,
            ),
            deployment_store=PilotDeploymentStore(
                self.projects, lock_root=self.releases
            ),
            host_verifier=host or self.host,
            privilege_probe=lambda: 0,
        )

    def _tree_digest(self):
        result = {}
        for path in sorted(self.root.rglob("*")):
            if path.is_file() and not path.is_symlink():
                result[str(path.relative_to(self.root))] = hashlib.sha256(path.read_bytes()).hexdigest()
            elif path.is_symlink():
                result[str(path.relative_to(self.root))] = "link:" + os.readlink(path)
        return result

    def test_plan_is_read_only_and_proposes_exact_live_incident_narrowing(self):
        before = self._tree_digest()
        plan = self.orchestrator.plan(REVISION_B)
        self.assertEqual(plan["status"], "blocked")
        self.assertTrue(plan["config_migration_required"])
        self.assertTrue(plan["config_migration"]["auto_proposable"])
        changes = {(item["agent"], item["field"]): item for item in plan["config_migration"]["changes"]}
        self.assertFalse(changes[("antigravity", "enabled")]["after"])
        self.assertEqual(changes[("antigravity", "capabilities")]["after"], [])
        self.assertEqual(changes[("claude-code", "fallback")]["after"], [])
        self.assertTrue(plan["recovery_compatible_with_previous"])
        self.assertFalse(plan["mutation_performed"])
        self.assertEqual(before, self._tree_digest())

    def test_full_40_hex_and_known_revision_are_required(self):
        for value in (REVISION_B[:12], "main", "v1", REVISION_B + "0"):
            with self.assertRaisesRegex(PilotDeploymentError, "full_40"):
                self.orchestrator.plan(value)
        with self.assertRaisesRegex(PilotReleaseError, "unknown_revision"):
            self.orchestrator.plan("c" * 40)

    def test_incompatible_config_without_approval_stops_before_any_mutation(self):
        before = self._tree_digest()
        result = self.orchestrator.deploy(REVISION_B)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(before, self._tree_digest())
        self.assertEqual(self.service.calls, [])

    def test_concurrent_deployment_is_rejected(self):
        store = PilotDeploymentStore(self.projects, lock_root=self.releases)
        self.assertEqual(store.lock_path.parent, self.releases)
        self.assertNotEqual(store.lock_path.parent, store.root)
        with store.lock("first"):
            with self.assertRaisesRegex(PilotDeploymentError, "already_running"):
                self.orchestrator.deploy(REVISION_B, approve_config_migration=True)

    def test_authorized_success_is_atomic_audited_and_preserves_canonical_repo(self):
        status_before = git("-C", self.project, "status", "--porcelain").stdout
        source_mode = stat.S_IMODE(self.agent_config.stat().st_mode)
        result = self.orchestrator.deploy(REVISION_B, approve_config_migration=True)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["release_id"], f"release_{REVISION_B}")
        self.assertEqual(self.manager.store.pointer().active_revision, REVISION_B)
        self.assertEqual(self.service.state(), "active")
        self.assertFalse(self.state.maintenance().enabled)
        migrated = json.loads(self.agent_config.read_text(encoding="utf-8"))
        self.assertFalse(migrated["agents"]["antigravity"]["enabled"])
        self.assertEqual(migrated["agents"]["antigravity"]["capabilities"], [])
        self.assertEqual(migrated["agents"]["claude-code"]["fallback"], [])
        self.assertEqual(stat.S_IMODE(self.agent_config.stat().st_mode), source_mode)
        backup = next((self.config / "backups").iterdir())
        self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), self.runtime_policy)
        transaction = PilotDeploymentStore(
            self.projects, lock_root=self.releases
        ).get(result["transaction_id"])
        self.assertEqual(transaction["status"], "success")
        self.assertEqual(transaction["principal"], "operator:local")
        self.assertNotIn("token", json.dumps(transaction).lower())
        stages = [item["stage"] for item in transaction["stages"]]
        self.assertLess(stages.index("config_migration"), stages.index("release_validate"))
        self.assertLess(stages.index("release_validate"), stages.index("release_activate"))
        self.assertIn("host_verify", stages)
        self.assertTrue(any(
            "validate_pilot_config.py" in " ".join(argv)
            for argv, _ in self.runner_calls
        ))
        self.assertEqual(list(self.config.glob(".agents.json.*.deploy.tmp")), [])
        self.assertFalse((self.projects / ".virtuoso" / "worktrees").exists())
        self.assertFalse((self.projects / ".virtuoso" / "integration").exists())
        self.assertEqual(git("-C", self.project, "status", "--porcelain").stdout, status_before)
        self.assertTrue(all(call[1].get("shell", False) is False for call in self.runner_calls))

    def test_compatible_policy_preserves_claude_codex_fallback(self):
        previous_policy = copy.deepcopy(self.old_policy)
        previous_policy["agents"]["claude-code"]["fallback"] = [
            "antigravity", "codex"
        ]
        previous_path = (
            self.releases / REVISION_A / "app" / "config"
            / "agents.pilot.example.json"
        )
        previous_path.write_text(json.dumps(previous_policy), encoding="utf-8")
        self.agent_config.write_text(json.dumps(self.target_policy), encoding="utf-8")
        result = self.orchestrator.deploy(REVISION_B)
        self.assertEqual(result["status"], "success")
        policy = json.loads(self.agent_config.read_text(encoding="utf-8"))
        self.assertEqual(policy["agents"]["claude-code"]["fallback"], ["codex"])
        self.assertFalse(policy["agents"]["antigravity"]["enabled"])
        with self.assertRaisesRegex(KeyError, "disabled"):
            AgentRegistry.from_file(self.agent_config).get_definition("antigravity")

    def test_existing_canonical_user_changes_survive_deployment_exactly(self):
        (self.project / "README.md").write_text("pilot\nuser edit\n", encoding="utf-8")
        (self.project / "notes.txt").write_text("untracked user note\n", encoding="utf-8")
        before = git(
            "-C", self.project, "status", "--porcelain=v1", "--untracked-files=all"
        ).stdout
        result = self.orchestrator.deploy(REVISION_B, approve_config_migration=True)
        self.assertEqual(result["status"], "success")
        after = git(
            "-C", self.project, "status", "--porcelain=v1", "--untracked-files=all"
        ).stdout
        self.assertEqual(after, before)
        self.assertEqual((self.project / "notes.txt").read_text(), "untracked user note\n")

    def test_prepare_failure_recovers_previous_service_and_exits_maintenance(self):
        with patch.object(self.manager, "prepare", side_effect=PilotReleaseError("prepare_failed")):
            result = self.orchestrator.deploy(REVISION_B, approve_config_migration=True)
        self.assertEqual(result["status"], "failed_recovered")
        self.assertEqual(self.manager.store.pointer().active_revision, REVISION_A)
        self.assertEqual(self.service.state(), "active")
        self.assertFalse(self.state.maintenance().enabled)
        self.assertEqual(json.loads(self.agent_config.read_text()), self.runtime_policy)

    def test_failure_output_and_durable_audit_redact_secrets(self):
        with patch.object(
            self.manager,
            "prepare",
            side_effect=PilotReleaseError("token=super-secret-value"),
        ):
            result = self.orchestrator.deploy(
                REVISION_B, approve_config_migration=True
            )
        self.assertEqual(result["status"], "failed_recovered")
        self.assertNotIn("super-secret-value", result["error"])
        record = PilotDeploymentStore(
            self.projects, lock_root=self.releases
        ).get(result["transaction_id"])
        self.assertNotIn("super-secret-value", json.dumps(record))

    def test_stop_failure_recovers_without_switching_or_config_mutation(self):
        self.service.fail_stop = True
        result = self.orchestrator.deploy(REVISION_B, approve_config_migration=True)
        self.assertEqual(result["status"], "failed_recovered")
        self.assertEqual(self.service.state(), "active")
        self.assertEqual(self.manager.store.pointer().active_revision, REVISION_A)
        self.assertEqual(json.loads(self.agent_config.read_text()), self.runtime_policy)

    def test_maintenance_entry_failure_leaves_running_service_unchanged(self):
        maintenance = DeploymentMaintenanceController(
            projects_root=self.projects, authorization=self.authorization
        )
        with patch.object(maintenance, "enter", side_effect=PermissionError("denied")):
            result = self._orchestrator(maintenance=maintenance).deploy(
                REVISION_B, approve_config_migration=True
            )
        self.assertEqual(result["status"], "failed_recovered")
        self.assertEqual(self.service.calls, [])
        self.assertEqual(self.service.state(), "active")

    def test_privileged_maintenance_is_published_to_service_group(self):
        runtime = RuntimeStore(self.projects)
        runtime.write_health({"state": "active", "owner_id": "supervisor:test"})
        health_before = runtime.health_path.stat()
        controller = DeploymentMaintenanceController(
            projects_root=self.projects,
            authorization=self.authorization,
            reader_group=self.service_group,
        )

        with patch(
            "virtuoso.storage.pilot_store.os.chown", wraps=os.chown
        ) as publish_owner:
            entered = controller.enter(
                "deployment started", principal=self.principal
            )

        metadata = controller.service.store.maintenance_path.stat()
        self.assertTrue(entered.enabled)
        publish_owner.assert_called_once_with(
            controller.service.store.maintenance_path,
            -1,
            os.getgid(),
            follow_symlinks=False,
        )
        self.assertEqual(metadata.st_uid, os.getuid())
        self.assertEqual(metadata.st_gid, os.getgid())
        self.assertEqual(stat.S_IMODE(metadata.st_mode), 0o640)
        self.assertFalse(controller.service.admission_allowed())

        exited = controller.exit("deployment recovered", principal=self.principal)

        metadata = controller.service.store.maintenance_path.stat()
        health_after = runtime.health_path.stat()
        self.assertFalse(exited.enabled)
        self.assertEqual(metadata.st_gid, os.getgid())
        self.assertEqual(stat.S_IMODE(metadata.st_mode), 0o640)
        self.assertTrue(controller.service.admission_allowed())
        self.assertFalse(controller.service.store.lock_path.exists())
        self.assertEqual(
            [record["event"] for record in runtime.read_events()],
            ["pilot.maintenance.entered", "pilot.maintenance.exited"],
        )
        self.assertEqual(
            (
                health_after.st_uid,
                health_after.st_gid,
                stat.S_IMODE(health_after.st_mode),
            ),
            (
                health_before.st_uid,
                health_before.st_gid,
                stat.S_IMODE(health_before.st_mode),
            ),
        )

    def test_activation_interruption_reconciles_then_rolls_back(self):
        calls = []
        def hook(stage):
            calls.append(stage)
            if len(calls) == 1:
                raise PilotReleaseError("activation_interrupted")
        self.manager.activation_hook = hook
        result = self.orchestrator.deploy(REVISION_B, approve_config_migration=True)
        self.assertEqual(result["status"], "failed_recovered")
        self.assertEqual(self.manager.store.pointer().active_revision, REVISION_A)
        self.assertEqual(result["recovery_status"], "recovered")
        self.assertFalse(self.state.maintenance().enabled)

    def test_target_start_failure_rolls_back_to_previous(self):
        self.service.fail_start_count = 1
        result = self.orchestrator.deploy(REVISION_B, approve_config_migration=True)
        self.assertEqual(result["status"], "failed_recovered")
        self.assertEqual(self.manager.store.pointer().active_revision, REVISION_A)
        self.assertEqual(self.service.state(), "active")

    def test_wrong_build_identity_rolls_back(self):
        wrong = DeploymentIdentity(
            1, self.identity.deployment_id, "24.0-pilot", REVISION_A, 24,
            "2026-08-28T00:00:00+00:00",
        )
        with patch("virtuoso.pilot_deployment.application_identity", return_value=wrong):
            result = self.orchestrator.deploy(REVISION_B, approve_config_migration=True)
        self.assertEqual(result["status"], "failed_recovered")
        self.assertIn("build_identity_mismatch", result["error"])
        self.assertEqual(self.manager.store.pointer().active_revision, REVISION_A)

    def test_host_failure_prevents_success_and_rolls_back(self):
        result = self._orchestrator(host=HostProbe("FAIL", "PASS")).deploy(
            REVISION_B, approve_config_migration=True
        )
        self.assertEqual(result["status"], "failed_recovered")
        self.assertEqual(self.manager.store.pointer().active_revision, REVISION_A)

    def test_failed_recovery_leaves_maintenance_enabled(self):
        result = self._orchestrator(host=HostProbe("FAIL", "FAIL")).deploy(
            REVISION_B, approve_config_migration=True
        )
        self.assertEqual(result["status"], "failed_maintenance_required")
        self.assertEqual(result["recovery_status"], "maintenance_required")
        self.assertTrue(self.state.maintenance().enabled)

    def test_preexisting_maintenance_is_preserved_on_success(self):
        self.state.write_maintenance(MaintenanceState(
            1, True, "2026-08-28T00:00:00+00:00", "operator:local",
            "operator investigation", "event-existing-maintenance",
        ))
        result = self.orchestrator.deploy(REVISION_B, approve_config_migration=True)
        self.assertEqual(result["status"], "success")
        self.assertTrue(self.state.maintenance().enabled)
        self.assertEqual(result["maintenance_state"], "enabled")

    def test_migration_rejects_symlink_and_never_replaces_target(self):
        real = self.config / "real-agents.json"
        real.write_bytes(self.agent_config.read_bytes())
        self.agent_config.unlink()
        os.symlink(real, self.agent_config)
        with self.assertRaisesRegex(PilotDeploymentError, "symlink"):
            self.orchestrator.plan(REVISION_B)
        self.assertEqual(json.loads(real.read_text()), self.runtime_policy)

    def test_ambiguous_or_widening_contract_is_not_auto_proposed(self):
        unsafe = copy.deepcopy(self.runtime_policy)
        unsafe["agents"]["codex"]["adapter"] = "tests.fakes:FakeAdapter"
        plan = plan_safe_agent_policy_narrowing(unsafe, self.target_policy)
        self.assertTrue(plan.required)
        self.assertFalse(plan.auto_proposable)
        self.assertIn("adapter_contract_changed", plan.blockers)
        self.assertIsNone(plan.proposed_policy)

        self.agent_config.write_text(json.dumps(unsafe), encoding="utf-8")
        deployment_plan = self.orchestrator.plan(REVISION_B)
        self.assertIn(
            "manually reconcile agents.json before deployment",
            deployment_plan["expected_actions"],
        )
        self.assertNotIn(
            "back up and atomically narrow agents.json",
            deployment_plan["expected_actions"],
        )

    def test_recovery_matrix_must_accept_narrowed_policy(self):
        incompatible_old = copy.deepcopy(self.old_policy)
        incompatible_old["agents"]["claude-code"]["enabled"] = False
        previous_path = self.releases / REVISION_A / "app" / "config" / "agents.pilot.example.json"
        previous_path.write_text(json.dumps(incompatible_old), encoding="utf-8")
        plan = self.orchestrator.plan(REVISION_B)
        self.assertFalse(plan["recovery_compatible_with_previous"])
        self.assertIn("previous_release_config_recovery_unproven", plan["blockers"])

    def test_missing_backup_or_nonactive_service_blocks_before_mutation(self):
        self.state.latest_verification_path.unlink()
        self.service.current = "inactive"
        plan = self.orchestrator.plan(REVISION_B)
        self.assertIn("verified_backup_required", plan["blockers"])
        self.assertIn("service_must_be_active_before_deploy", plan["blockers"])

    def test_service_controller_uses_fixed_argv_and_real_runner_uses_shell_false(self):
        calls = []
        states = iter(("inactive", "active"))
        def runner(argv, **kwargs):
            calls.append((tuple(argv), kwargs))
            if argv[1] == "is-active":
                value = next(states)
                return subprocess.CompletedProcess(argv, 0, value + "\n", "")
            return subprocess.CompletedProcess(argv, 0, "", "")
        controller = SystemdServiceController(command_runner=runner)
        controller.stop()
        controller.start()
        self.assertEqual(calls[0][0], ("systemctl", "stop", "virtuoso.service"))
        self.assertEqual(calls[2][0], ("systemctl", "start", "virtuoso.service"))
        with self.assertRaisesRegex(PilotDeploymentError, "unit_invalid"):
            SystemdServiceController(command_runner=runner, unit="other.service")
        with patch("virtuoso.release_operations.subprocess.run") as process:
            process.return_value = subprocess.CompletedProcess(["true"], 0, "", "")
            run_command(("true",))
            self.assertFalse(process.call_args.kwargs["shell"])
            self.assertIsInstance(process.call_args.args[0], list)

    def test_nonroot_apply_is_refused_but_plan_remains_available(self):
        orchestrator = PilotDeploymentOrchestrator(
            manager=self.manager,
            principal=self.principal,
            runtime_agent_config=self.agent_config,
            service=self.service,
            maintenance=DeploymentMaintenanceController(
                projects_root=self.projects, authorization=self.authorization
            ),
            deployment_store=PilotDeploymentStore(
                self.projects, lock_root=self.releases
            ),
            host_verifier=self.host,
            privilege_probe=lambda: 1000,
        )
        self.assertEqual(orchestrator.plan(REVISION_B)["stage"], "plan")
        with self.assertRaisesRegex(PilotDeploymentError, "requires_root"):
            orchestrator.deploy(REVISION_B, approve_config_migration=True)


if __name__ == "__main__":
    unittest.main()
