import tempfile
import unittest
from pathlib import Path

from virtuoso.configuration import ConfigurationError, Settings


class ConfigurationTests(unittest.TestCase):
    def test_web_defaults_to_loopback(self):
        settings = Settings.from_environment({})
        self.assertEqual(settings.web_host, "127.0.0.1")
        self.assertFalse(settings.allow_external_web)

    def test_external_bind_requires_explicit_opt_in(self):
        with self.assertRaises(ConfigurationError):
            Settings.from_environment({"VIRTUOSO_WEB_HOST": "0.0.0.0"})
        settings = Settings.from_environment(
            {
                "VIRTUOSO_WEB_HOST": "0.0.0.0",
                "VIRTUOSO_ALLOW_EXTERNAL_WEB": "true",
            }
        )
        self.assertEqual(settings.web_host, "0.0.0.0")

    def test_supervisor_defaults_are_safe_and_overridable(self):
        defaults = Settings.from_environment({})
        self.assertTrue(defaults.supervisor_enabled)
        self.assertEqual(defaults.orphan_policy, "blocked")
        self.assertEqual(defaults.max_retries, 0)
        self.assertEqual(defaults.supervisor_lease_heartbeat_seconds, 5)
        self.assertEqual(defaults.supervisor_lease_timeout_seconds, 30)
        self.assertEqual(defaults.event_outbox_retry_seconds, 30)
        self.assertEqual(defaults.max_parallel_tasks, 1)
        self.assertEqual(defaults.workspace_mode, "shared")
        self.assertEqual(defaults.review_mode, "operator")
        self.assertEqual(defaults.max_diff_bytes, 256 * 1024)
        self.assertIsNone(defaults.cost_per_input_token)
        self.assertIsNone(defaults.cost_per_output_token)
        self.assertEqual(defaults.usage_currency, "USD")
        self.assertEqual(defaults.web_principal, "operator:local")
        self.assertIsNone(defaults.telegram_default_agent)
        self.assertEqual(
            defaults.authorization_config,
            defaults.repository_root / "config" / "authorization.json",
        )
        self.assertEqual(
            defaults.retention_config,
            defaults.repository_root / "config" / "retention.json",
        )
        self.assertEqual(
            defaults.validation_config,
            defaults.repository_root / "config" / "validation.json",
        )
        self.assertEqual(
            defaults.worktree_root,
            defaults.projects_root / ".virtuoso" / "worktrees",
        )

        configured = Settings.from_environment(
            {
                "VIRTUOSO_ORPHAN_POLICY": "retry",
                "VIRTUOSO_MAX_RETRIES": "2",
                "VIRTUOSO_HEARTBEAT_SECONDS": "10",
                "VIRTUOSO_SUPERVISOR_LEASE_HEARTBEAT_SECONDS": "2",
                "VIRTUOSO_SUPERVISOR_LEASE_TIMEOUT_SECONDS": "9",
                "VIRTUOSO_EVENT_OUTBOX_RETRY_SECONDS": "7",
                "VIRTUOSO_MAX_PARALLEL_TASKS": "3",
                "VIRTUOSO_WORKSPACE_MODE": "worktree",
                "VIRTUOSO_MAX_DIFF_BYTES": "4096",
                "VIRTUOSO_REVIEW_MODE": "operator",
                "VIRTUOSO_WEB_PRINCIPAL": "operator:configured",
                "VIRTUOSO_AUTHORIZATION_CONFIG": "/tmp/authorization.json",
                "VIRTUOSO_TELEGRAM_DEFAULT_AGENT": "auto",
                "VIRTUOSO_COST_PER_INPUT_TOKEN": "0.000001",
                "VIRTUOSO_COST_PER_OUTPUT_TOKEN": "0.000002",
                "VIRTUOSO_USAGE_CURRENCY": "EUR",
            }
        )
        self.assertEqual(configured.orphan_policy, "retry")
        self.assertEqual(configured.max_retries, 2)
        self.assertEqual(configured.heartbeat_seconds, 10)
        self.assertEqual(configured.supervisor_lease_heartbeat_seconds, 2)
        self.assertEqual(configured.supervisor_lease_timeout_seconds, 9)
        self.assertEqual(configured.event_outbox_retry_seconds, 7)
        self.assertEqual(configured.max_parallel_tasks, 3)
        self.assertEqual(configured.workspace_mode, "worktree")
        self.assertEqual(configured.max_diff_bytes, 4096)
        self.assertEqual(configured.web_principal, "operator:configured")
        self.assertEqual(configured.telegram_default_agent, "auto")
        self.assertEqual(configured.cost_per_input_token, "0.000001")
        self.assertEqual(configured.cost_per_output_token, "0.000002")
        self.assertEqual(configured.usage_currency, "EUR")
        self.assertEqual(
            configured.authorization_config, Path("/tmp/authorization.json")
        )

        with self.assertRaises(ConfigurationError):
            Settings.from_environment({"VIRTUOSO_ORPHAN_POLICY": "unsafe"})
        with self.assertRaises(ConfigurationError):
            Settings.from_environment(
                {
                    "VIRTUOSO_SUPERVISOR_LEASE_HEARTBEAT_SECONDS": "30",
                    "VIRTUOSO_SUPERVISOR_LEASE_TIMEOUT_SECONDS": "30",
                }
            )
        with self.assertRaises(ConfigurationError):
            Settings.from_environment(
                {"VIRTUOSO_EVENT_OUTBOX_RETRY_SECONDS": "0"}
            )
        with self.assertRaises(ConfigurationError):
            Settings.from_environment({"VIRTUOSO_MAX_PARALLEL_TASKS": "0"})
        with self.assertRaises(ConfigurationError):
            Settings.from_environment({"VIRTUOSO_WORKSPACE_MODE": "unsafe"})
        with self.assertRaises(ConfigurationError):
            Settings.from_environment({"VIRTUOSO_REVIEW_MODE": "agent"})
        with self.assertRaises(ConfigurationError):
            Settings.from_environment({"VIRTUOSO_MAX_DIFF_BYTES": "0"})
        with self.assertRaises(ConfigurationError):
            Settings.from_environment({"VIRTUOSO_WEB_PRINCIPAL": "invalid"})
        with self.assertRaises(ConfigurationError):
            Settings.from_environment({"VIRTUOSO_COST_PER_INPUT_TOKEN": "0.1"})
        with self.assertRaises(ConfigurationError):
            Settings.from_environment({
                "VIRTUOSO_COST_PER_INPUT_TOKEN": "-1",
                "VIRTUOSO_COST_PER_OUTPUT_TOKEN": "0.1",
            })


if __name__ == "__main__":
    unittest.main()
