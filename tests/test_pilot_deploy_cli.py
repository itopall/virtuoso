import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from scripts import virtuoso_pilot


REVISION = "d" * 40


class PilotDeployCliTests(unittest.TestCase):
    def test_plan_json_calls_only_read_only_plan(self):
        orchestrator = Mock()
        orchestrator.plan.return_value = {
            "status": "ready", "stage": "plan", "revision": REVISION,
            "config_migration_required": False, "blockers": [],
        }
        output = io.StringIO()
        with patch.object(virtuoso_pilot, "_orchestrator", return_value=orchestrator):
            with redirect_stdout(output):
                code = virtuoso_pilot.main(["--json", "deploy", REVISION, "--plan"])
        self.assertEqual(code, 0)
        orchestrator.plan.assert_called_once_with(REVISION)
        orchestrator.deploy.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["status"], "ready")

    def test_config_migration_flag_is_explicitly_forwarded(self):
        orchestrator = Mock()
        orchestrator.deploy.return_value = {
            "status": "success", "stage": "complete", "revision": REVISION,
            "config_migration_required": True, "recovery_status": "not_required",
        }
        with patch.object(virtuoso_pilot, "_orchestrator", return_value=orchestrator):
            with redirect_stdout(io.StringIO()):
                code = virtuoso_pilot.main([
                    "deploy", REVISION, "--approve-config-migration"
                ])
        self.assertEqual(code, 0)
        orchestrator.deploy.assert_called_once_with(
            REVISION, approve_config_migration=True
        )

    def test_recovery_states_have_distinct_nonzero_exit_codes(self):
        for status, expected in (
            ("failed_recovered", 3), ("failed_maintenance_required", 4),
            ("blocked", 2),
        ):
            with self.subTest(status=status):
                orchestrator = Mock()
                orchestrator.deploy.return_value = {
                    "status": status, "stage": "recovery", "revision": REVISION,
                    "config_migration_required": False,
                    "recovery_status": status,
                }
                with patch.object(
                    virtuoso_pilot, "_orchestrator", return_value=orchestrator
                ):
                    with redirect_stdout(io.StringIO()):
                        code = virtuoso_pilot.main(["deploy", REVISION])
                self.assertEqual(code, expected)


if __name__ == "__main__":
    unittest.main()
