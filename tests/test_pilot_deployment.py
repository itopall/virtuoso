import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.configuration import Settings
from virtuoso.core.authorization import (
    AuthorizationDenied,
    AuthorizationService,
    Capability,
    Principal,
    PrincipalGrant,
    PrincipalSource,
    PrincipalType,
    StaticAuthorizationPolicy,
)
from virtuoso.core.models import TaskStatus, WorkspaceState, WorkspaceStatus
from virtuoso.core.pilot import (
    ConfigValidationReport,
    HostPreflightReport,
    MaintenanceState,
    PilotCheck,
    PilotCheckStatus,
)
from virtuoso.core.task_service import CoordinationService
from virtuoso.pilot_operations import (
    PilotBackupManager,
    PilotOperationError,
    agent_policy_baseline_check,
    run_host_preflight,
    validate_pilot_configuration,
)
from virtuoso.storage.pilot_store import PilotStateStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.runtime import RuntimeStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.gateways.web import _pilot_operations_page


ROOT = Path(__file__).resolve().parents[1]


def registry():
    return AgentRegistry(
        [AgentDefinition(
            key="fake", adapter_path="tests.fakes:FakeAdapter", display_name="Fake",
            enabled=True, executable="true", timeout_seconds=1,
        )],
        default_agent="fake",
    )


def git(*argv):
    return subprocess.run(
        ["git", *map(str, argv)], check=True, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


class PilotDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.projects.mkdir()
        self.project_path = self.projects / "demo"
        self.project_path.mkdir()
        git("init", "-b", "main", self.project_path)
        git("-C", self.project_path, "config", "user.email", "pilot@example.invalid")
        git("-C", self.project_path, "config", "user.name", "Pilot Test")
        (self.project_path / "README.md").write_text("pilot\n", encoding="utf-8")
        git("-C", self.project_path, "add", "README.md")
        git("-C", self.project_path, "commit", "-m", "initial")
        ProjectStore.from_name(self.projects, "demo")

    def tearDown(self):
        self.temporary.cleanup()

    def _settings(self):
        config = self.root / "config"
        config.mkdir(exist_ok=True)
        claude = self.root / "claude"
        if not claude.exists():
            os.symlink(shutil.which("true"), claude)
        agents = {
            "schema_version": 1,
            "default_agent": "claude-code",
            "agents": {
                "claude-code": {
                    "adapter": "virtuoso.agents.claude:ClaudeAdapter",
                    "display_name": "Fake Claude",
                    "enabled": True,
                    "executable": str(claude),
                    "timeout_seconds": 1,
                    "capabilities": ["code.modify"],
                    "fallback": [],
                    "fallback_on": [],
                }
            },
        }
        (config / "agents.json").write_text(json.dumps(agents), encoding="utf-8")
        authorization = json.loads(
            (ROOT / "config" / "authorization.pilot.example.json").read_text(
                encoding="utf-8"
            )
        )
        authorization["principals"]["operator:pilot"]["display_name"] = "Test Operator"
        (config / "pilot-auth.json").write_text(
            json.dumps(authorization), encoding="utf-8"
        )
        shutil.copy2(
            ROOT / "config" / "authorization.pilot.example.json",
            config / "authorization.pilot.example.json",
        )
        for name in ("validation.json", "retention.json", "analyzers.json", "reviewers.json", "planners.json"):
            shutil.copy2(ROOT / "config" / name, config / name)
        return Settings.from_environment({
            "VIRTUOSO_REPOSITORY_ROOT": str(self.root),
            "VIRTUOSO_PROJECTS_ROOT": str(self.projects),
            "VIRTUOSO_AGENT_CONFIG": str(config / "agents.json"),
            "VIRTUOSO_AUTHORIZATION_CONFIG": str(config / "pilot-auth.json"),
            "VIRTUOSO_VALIDATION_CONFIG": str(config / "validation.json"),
            "VIRTUOSO_RETENTION_CONFIG": str(config / "retention.json"),
            "VIRTUOSO_ANALYZER_CONFIG": str(config / "analyzers.json"),
            "VIRTUOSO_REVIEWER_CONFIG": str(config / "reviewers.json"),
            "VIRTUOSO_PLANNER_CONFIG": str(config / "planners.json"),
            "VIRTUOSO_REMOTE_DELIVERY_ENABLED": "false",
            "VIRTUOSO_GITHUB_PR_ENABLED": "false",
            "VIRTUOSO_ALLOW_EXTERNAL_WEB": "false",
            "VIRTUOSO_MAX_PARALLEL_TASKS": "1",
        })

    def _maintenance(self):
        PilotStateStore(self.projects).write_maintenance(MaintenanceState(
            1, True, "2026-08-20T00:00:00+00:00", "operator:test",
            "quiescent backup", "event_test_maintenance",
        ))

    def test_pilot_preflight_healthy_fake_host_passes(self):
        report = run_host_preflight(
            self._settings(), minimum_free_gb=0, hard_fail_free_gb=0,
            expected_user=None,
        )
        self.assertEqual(report.status, PilotCheckStatus.PASS)

    def test_pilot_preflight_missing_git_fails(self):
        report = run_host_preflight(
            self._settings(), minimum_free_gb=0, hard_fail_free_gb=0,
            git_executable="",
        )
        self.assertEqual(report.status, PilotCheckStatus.FAIL)
        self.assertEqual(next(item for item in report.checks if item.name == "git_executable").status, PilotCheckStatus.FAIL)

    def test_pilot_configuration_preserves_safe_defaults_and_bad_auth_fails(self):
        settings = self._settings()
        report = validate_pilot_configuration(settings)
        self.assertEqual(report.status, PilotCheckStatus.PASS)
        safe = next(item for item in report.checks if item.name == "safe_defaults")
        self.assertEqual(safe.status, PilotCheckStatus.PASS)
        settings.authorization_config.write_text("not-json", encoding="utf-8")
        self.assertEqual(validate_pilot_configuration(settings).status, PilotCheckStatus.FAIL)

    def test_pilot_configuration_rejects_shutdown_budget_beyond_systemd_timeout(self):
        settings = self._settings()
        object.__setattr__(settings, "supervisor_drain_seconds", 40)
        object.__setattr__(settings, "cancel_grace_seconds", 5)

        report = validate_pilot_configuration(settings)

        check = next(
            item for item in report.checks
            if item.name == "graceful_shutdown_budget"
        )
        self.assertEqual(check.status, PilotCheckStatus.FAIL)

    def test_pilot_configuration_rejects_non_pilot_agent_policy_baseline(self):
        settings = self._settings()
        object.__setattr__(settings, "agent_policy_baseline", "desktop")

        report = validate_pilot_configuration(settings)

        self.assertEqual(report.status, PilotCheckStatus.FAIL)
        check = next(
            item for item in report.checks
            if item.name == "agent_policy_baseline"
        )
        self.assertEqual(check.status, PilotCheckStatus.FAIL)
        self.assertEqual(check.details["agent_policy_baseline"], "desktop")

    def test_agent_policy_baseline_check_matches_pilot_configuration_report(self):
        cases = (
            ("pilot", "pilot", PilotCheckStatus.PASS),
            ("desktop", "desktop", PilotCheckStatus.WARN),
            ("desktop", "pilot", PilotCheckStatus.FAIL),
        )
        for baseline, profile, expected in cases:
            with self.subTest(baseline=baseline, profile=profile):
                settings = self._settings()
                object.__setattr__(settings, "agent_policy_baseline", baseline)
                object.__setattr__(settings, "deployment_profile", profile)
                check = agent_policy_baseline_check(settings)
                self.assertEqual(check.status, expected)
                self.assertEqual(
                    dict(check.details),
                    {"agent_policy_baseline": baseline, "deployment_profile": profile},
                )
                report = validate_pilot_configuration(settings)
                self.assertIn(check, report.checks)

    def test_pilot_remote_provider_absence_is_irrelevant_while_remote_disabled(self):
        report = run_host_preflight(self._settings(), minimum_free_gb=0, hard_fail_free_gb=0)
        remote = next(item for item in report.checks if item.name == "remote_disabled_first")
        self.assertEqual(remote.status, PilotCheckStatus.PASS)

    def test_pilot_preflight_accepts_bound_port_owned_by_running_service(self):
        with patch("virtuoso.pilot_operations.socket.socket") as socket_type:
            socket_type.return_value.__enter__.return_value.bind.side_effect = OSError(
                "address already in use"
            )
            report = run_host_preflight(
                self._settings(), minimum_free_gb=0, hard_fail_free_gb=0,
                probe_web_port=True, web_service_running=True,
            )
        check = next(item for item in report.checks if item.name == "web_bind_port")
        self.assertEqual(check.status, PilotCheckStatus.PASS)
        self.assertTrue(check.details["expected_in_use"])

    def test_pilot_maintenance_blocks_new_claim_but_leaves_reads_available(self):
        service = CoordinationService(
            repository_root=self.root, projects_root=self.projects,
            agent_registry=registry(),
            system_config_summary={"schema_version": 1, "supervisor_enabled": False},
        )
        operator = Principal.local_operator()
        submission = service.submit_task("work", project_name="demo", agent="fake", principal=operator)
        entered = service.set_maintenance_state(True, "backup window", principal=operator)
        self.assertTrue(entered["enabled"])
        maintenance_path = PilotStateStore(self.projects).maintenance_path
        self.assertEqual(stat.S_IMODE(maintenance_path.stat().st_mode), 0o600)
        outcome = service.execute_task("demo", submission.task_id)
        self.assertEqual(outcome.result.error_type, "maintenance_mode")
        self.assertEqual(TaskStore(ProjectStore.from_name(self.projects, "demo")).get_task(submission.task_id).state.status, TaskStatus.QUEUED)
        self.assertIn("status", service.get_system_health_report(principal=operator))
        self.assertFalse(service.set_maintenance_state(False, "backup complete", principal=operator)["enabled"])
        self.assertEqual(stat.S_IMODE(maintenance_path.stat().st_mode), 0o600)

    def test_pilot_agent_cannot_receive_maintenance_authority(self):
        agent = Principal("agent:bad", PrincipalType.AGENT, "Bad", PrincipalSource.AGENT, True)
        policy = StaticAuthorizationPolicy(
            schema_version=1,
            roles={"bad": frozenset({Capability.OBSERVABILITY_READ, Capability.OPERATIONS_MAINTENANCE})},
            grants={agent.principal_id: PrincipalGrant(agent, ("bad",), frozenset({"*"}))},
            policy_id="bad-v1",
        )
        service = CoordinationService(
            repository_root=self.root, projects_root=self.projects,
            agent_registry=registry(), authorization=AuthorizationService(policy),
            system_config_summary={"schema_version": 1, "supervisor_enabled": False},
        )
        with self.assertRaises(AuthorizationDenied):
            service.set_maintenance_state(True, "overreach", principal=agent)

    def test_pilot_quiescent_backup_verify_and_empty_restore(self):
        self._maintenance()
        manager = PilotBackupManager(projects_root=self.projects, repository_root=ROOT)
        backup = manager.create_backup(self.root / "backups", projects=["demo"])
        manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["projects"], ["demo"])
        self.assertEqual(manifest["ai_metadata"][0]["kind"], "runtime_state")
        self.assertEqual(manifest["ai_metadata"][0]["path"], "projects/demo/state")
        self.assertTrue(manifest["manifest_fingerprint"].startswith("sha256:"))
        verified = manager.verify_backup(backup)
        self.assertEqual(verified.result, "verified")
        restored = self.root / "restored"
        drill = manager.restore_backup(backup, restored)
        self.assertEqual(drill.result, "restore_verified")
        self.assertEqual((restored / "demo" / "README.md").read_text(encoding="utf-8"), "pilot\n")
        self.assertTrue(
            (restored / ".virtuoso" / "projects" / "demo" / "meta.json").is_file()
        )
        git("-C", restored / "demo", "fsck", "--full")

    def test_pilot_active_task_blocks_backup_without_finalized_output(self):
        store = TaskStore(ProjectStore.from_name(self.projects, "demo"))
        store.create_task("active", "fake", task_id="task_active")
        store.claim_for_execution("task_active")
        self._maintenance()
        destination = self.root / "backups"
        with self.assertRaisesRegex(PilotOperationError, "not_quiescent"):
            PilotBackupManager(projects_root=self.projects).create_backup(destination, projects=["demo"])
        self.assertFalse(destination.exists())

    def test_pilot_running_service_blocks_backup_even_when_tasks_are_idle(self):
        self._maintenance()
        RuntimeStore(self.projects).write_health({"state": "active", "owner_id": "supervisor:test"})
        with self.assertRaisesRegex(PilotOperationError, "service_stopped"):
            PilotBackupManager(projects_root=self.projects).create_backup(
                self.root / "backups", projects=["demo"]
            )

    def test_pilot_dirty_repository_blocks_backup(self):
        (self.project_path / "dirty.txt").write_text("uncommitted", encoding="utf-8")
        self._maintenance()
        with self.assertRaisesRegex(PilotOperationError, "dirty_canonical"):
            PilotBackupManager(projects_root=self.projects).create_backup(self.root / "backups", projects=["demo"])

    def test_pilot_dirty_preserved_workspace_blocks_backup(self):
        worktree = self.root / "worktree"
        git("clone", self.project_path, worktree)
        (worktree / "dirty.txt").write_text("uncommitted", encoding="utf-8")
        WorkspaceStore(ProjectStore.from_name(self.projects, "demo")).create(WorkspaceState(
            1, "workspace_0123456789abcdef0123456789abcdef", "demo", "task_workspace",
            1, str(self.project_path), str(worktree), "task/workspace", "0" * 40,
            "2026-08-20T00:00:00+00:00", WorkspaceStatus.COMPLETED,
        ))
        self._maintenance()
        with self.assertRaisesRegex(PilotOperationError, "dirty_authoritative_workspace"):
            PilotBackupManager(projects_root=self.projects).create_backup(self.root / "backups", projects=["demo"])

    def test_pilot_backup_checksum_tamper_fails(self):
        self._maintenance()
        manager = PilotBackupManager(projects_root=self.projects)
        backup = manager.create_backup(self.root / "backups", projects=["demo"])
        target = next(path for path in backup.rglob("*") if path.is_file() and path.name != "manifest.json")
        target.write_bytes(target.read_bytes() + b"tamper")
        with self.assertRaisesRegex(PilotOperationError, "checksum_mismatch"):
            manager.verify_backup(backup)

    def test_pilot_restore_rejects_nonempty_destination(self):
        self._maintenance()
        manager = PilotBackupManager(projects_root=self.projects)
        backup = manager.create_backup(self.root / "backups", projects=["demo"])
        destination = self.root / "restore"
        destination.mkdir()
        (destination / "keep.txt").write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(PilotOperationError, "must_be_empty"):
            manager.restore_backup(backup, destination)

    def test_pilot_restore_rejects_symlink_destination(self):
        self._maintenance()
        manager = PilotBackupManager(projects_root=self.projects)
        backup = manager.create_backup(self.root / "backups", projects=["demo"])
        actual = self.root / "actual"
        actual.mkdir()
        link = self.root / "restore-link"
        link.symlink_to(actual, target_is_directory=True)
        with self.assertRaisesRegex(PilotOperationError, "symlink_rejected"):
            manager.restore_backup(backup, link)

    def test_pilot_manifest_path_traversal_fails_closed(self):
        self._maintenance()
        manager = PilotBackupManager(projects_root=self.projects)
        backup = manager.create_backup(self.root / "backups", projects=["demo"])
        raw = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        raw["checksums"]["../escape"] = next(iter(raw["checksums"].values()))
        (backup / "manifest.json").write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "path_invalid"):
            manager.verify_backup(backup)

    def test_pilot_readiness_separates_warnings_from_critical_ambiguity(self):
        service = CoordinationService(
            repository_root=self.root, projects_root=self.projects,
            agent_registry=registry(),
            system_config_summary={"schema_version": 1, "supervisor_enabled": False, "remote_delivery_enabled": False},
        )
        operator = Principal.local_operator()
        passed = PilotCheck("evidence", PilotCheckStatus.PASS, "passed", {})
        preflight = HostPreflightReport.create("now", "Linux", [passed])
        config = ConfigValidationReport.create("now", [passed])
        report = service.get_pilot_readiness_report(principal=operator, preflight=preflight, configuration=config, smoke_results={"passed": True})
        self.assertTrue(report["readiness"])
        self.assertEqual(report["status"], "ready_with_warnings")
        service.runtime.record_issue(project="demo", path="operation:x", record_type="journal_ambiguous", error="test")
        blocked = service.get_pilot_readiness_report(principal=operator, preflight=preflight, configuration=config, smoke_results={"passed": True})
        self.assertFalse(blocked["readiness"])
        self.assertEqual(blocked["status"], "not_ready")

    def test_pilot_runtime_corruption_has_stable_non_mutating_issue_reference(self):
        runtime = RuntimeStore(self.projects)
        runtime.root.mkdir(parents=True, exist_ok=True)
        runtime.audit_path.write_text("not-json\n", encoding="utf-8")
        original = runtime.audit_path.read_bytes()
        _, first = runtime.scan_events()
        _, second = runtime.scan_events()
        self.assertEqual(first[0]["issue_id"], second[0]["issue_id"])
        self.assertFalse(first[0]["source_record_mutated"])
        self.assertEqual(runtime.audit_path.read_bytes(), original)

    def test_pilot_systemd_unit_is_non_root_conservative_and_hardened(self):
        unit = (ROOT / "deploy" / "systemd" / "virtuoso.service").read_text(encoding="utf-8")
        for expected in (
            "User=virtuoso", "Restart=on-failure", "RestartSec=5",
            "KillSignal=SIGTERM", "NoNewPrivileges=true", "PrivateTmp=true",
            "KillMode=mixed", "ProtectSystem=strict", "TimeoutStopSec=45",
        ):
            self.assertIn(expected, unit)
        self.assertNotIn("User=root", unit)
        launcher = (ROOT / "scripts" / "run_pilot_service.py").read_text(encoding="utf-8")
        self.assertIn("signal.SIGTERM", launcher)
        self.assertIn("child.terminate()", launcher)
        self.assertNotIn("child.kill()", launcher)

    def test_pilot_invariant_runner_has_unique_local_test_classes(self):
        from scripts.run_invariant_tests import _flatten, suite

        selected = list(_flatten(suite(ROOT)))
        ids = [item.id() for item in selected]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertFalse(any(
            item.startswith("test_planner_dag.PlannerDagTests.") for item in ids
        ))
        self.assertTrue(any(
            item.startswith("test_plan_publish.PlanPublishTests.") for item in ids
        ))

    def test_pilot_web_view_escapes_evidence_and_has_no_restore_action(self):
        page = _pilot_operations_page(
            {
                "status": "ready_with_warnings", "liveness": True,
                "readiness": True, "warnings": ["<script>alert(1)</script>"],
                "health": {"checks": [{"name": "storage", "status": "pass", "summary": "<b>safe</b>"}]},
                "backup_verification": None,
            },
            {"enabled": False, "reason": "<img src=x>", "changed_by": "operator:test"},
            can_maintain=True,
        )
        self.assertNotIn("<script>alert", page)
        self.assertNotIn("<img src=x>", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("restore_pilot", page)
        self.assertIn("No destructive restore action", page)


if __name__ == "__main__":
    unittest.main()
