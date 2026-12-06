import json
import tempfile
import unittest
from pathlib import Path

from virtuoso.agents.policy import (
    AgentPolicyCompatibilityError,
    inspect_agent_policy_compatibility,
    load_compatible_agent_registry,
    release_agent_policy_path,
    resolve_release_agent_policy_path,
)
from virtuoso.agents.registry import default_agent_config_path
from virtuoso.bootstrap import create_service
from virtuoso.configuration import ConfigurationError, Settings


class AgentPolicyCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.release = self.root / "release-agents.json"
        self.runtime = self.root / "runtime-agents.json"
        self.payload = json.loads(
            release_agent_policy_path().read_text(encoding="utf-8")
        )
        self._write(self.release, self.payload)
        self._write(self.runtime, self.payload)

    def tearDown(self):
        self.temporary.cleanup()

    @staticmethod
    def _write(path, payload):
        path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")

    def _inspect(self):
        return inspect_agent_policy_compatibility(
            self.runtime, release_policy_path=self.release
        )[0]

    def test_identical_policy_passes(self):
        report = self._inspect()
        self.assertTrue(report.compatible)
        self.assertEqual(report.issues, ())
        self.assertEqual(
            load_compatible_agent_registry(
                self.runtime, release_policy_path=self.release
            ).keys(),
            ["claude-code", "codex"],
        )

    def test_restrictive_operator_differences_and_custom_runtime_root_pass(self):
        runtime = json.loads(json.dumps(self.payload))
        runtime["default_agent"] = "codex"
        claude = runtime["agents"]["claude-code"]
        claude["capabilities"] = ["code.modify", "test.write"]
        claude["fallback"] = []
        claude["fallback_on"] = []
        claude["priority"] = 1
        claude["timeout_seconds"] = 120
        claude["display_name"] = "Operator Claude"
        for values in runtime["agents"].values():
            executable = Path(values["executable"])
            values["executable"] = str(
                self.root / "operator-runtime" / "bin" / executable.name
            )
            for requirement in values.get("runtime_requirements", []):
                requirement["executable"] = str(
                    self.root
                    / "operator-runtime"
                    / "node"
                    / "bin"
                    / Path(requirement["executable"]).name
                )
        runtime["agents"]["codex"]["runtime_requirements"][0][
            "minimum_version"
        ] = "18.0.0"
        runtime["agents"]["operator-future"] = {
            "adapter": "example:FutureAdapter",
            "display_name": "Future",
            "enabled": False,
            "executable": str(self.root / "operator-runtime" / "bin" / "future"),
            "timeout_seconds": 30,
            "capabilities": [],
            "priority": 1,
            "roles": [],
            "fallback": [],
            "fallback_on": [],
        }
        self._write(self.runtime, runtime)

        self.assertTrue(self._inspect().compatible)

    def test_exact_live_incident_is_incompatible(self):
        runtime = json.loads(json.dumps(self.payload))
        runtime["agents"]["claude-code"]["fallback"] = ["antigravity"]
        antigravity = runtime["agents"]["antigravity"]
        antigravity["enabled"] = True
        antigravity["capabilities"] = ["code.modify", "test.write"]
        self._write(self.runtime, runtime)

        report = self._inspect()
        codes = {item.code for item in report.issues}
        self.assertFalse(report.compatible)
        self.assertIn("fallback_expansion", codes)
        self.assertIn("agent_enabled_expansion", codes)
        self.assertIn("capability_expansion", codes)
        antigravity_detail = next(
            item for item in report.agents if item["key"] == "antigravity"
        )
        self.assertTrue(antigravity_detail["runtime_enabled"])
        self.assertFalse(antigravity_detail["release_enabled"])
        with self.assertRaises(AgentPolicyCompatibilityError):
            load_compatible_agent_registry(
                self.runtime, release_policy_path=self.release
            )

    def test_enabled_capability_fallback_and_trigger_expansions_fail(self):
        cases = {
            "enabled": lambda payload: payload["agents"]["antigravity"].update({
                "enabled": True,
                "capabilities": ["code.modify"],
            }),
            "capability": lambda payload: payload["agents"]["codex"][
                "capabilities"
            ].append("research.perform"),
            "fallback": lambda payload: payload["agents"]["codex"].update({
                "fallback": ["claude-code"]
            }),
            "fallback_on": lambda payload: payload["agents"]["claude-code"][
                "fallback_on"
            ].append("nonzero_exit"),
        }
        for name, mutate in cases.items():
            with self.subTest(name=name):
                runtime = json.loads(json.dumps(self.payload))
                mutate(runtime)
                self._write(self.runtime, runtime)
                self.assertFalse(self._inspect().compatible)

    def test_adapter_executable_and_runtime_probe_contracts_fail_closed(self):
        cases = {
            "adapter": lambda payload: payload["agents"]["codex"].update({
                "adapter": "example:UnsafeAdapter"
            }),
            "relative_executable": lambda payload: payload["agents"]["codex"].update({
                "executable": "codex"
            }),
            "renamed_executable": lambda payload: payload["agents"]["codex"].update({
                "executable": str(self.root / "bin" / "codex-wrapper")
            }),
            "probe_removed": lambda payload: payload["agents"]["codex"].update({
                "runtime_requirements": []
            }),
            "minimum_weakened": lambda payload: payload["agents"]["codex"][
                "runtime_requirements"
            ][0].update({"minimum_version": "14.0.0"}),
        }
        for name, mutate in cases.items():
            with self.subTest(name=name):
                runtime = json.loads(json.dumps(self.payload))
                mutate(runtime)
                self._write(self.runtime, runtime)
                self.assertFalse(self._inspect().compatible)

    def test_missing_and_invalid_runtime_config_fail_closed(self):
        self.runtime.unlink()
        report = self._inspect()
        self.assertFalse(report.compatible)
        self.assertEqual(report.issues[0].code, "runtime_policy_invalid")
        self.runtime.symlink_to(self.release)
        self.assertFalse(self._inspect().compatible)
        self.runtime.unlink()
        self.runtime.write_text("not-json", encoding="utf-8")
        self.assertFalse(self._inspect().compatible)

    def test_service_initialization_rejects_live_incident_policy(self):
        runtime = json.loads(json.dumps(self.payload))
        runtime["agents"]["claude-code"]["fallback"] = ["antigravity"]
        runtime["agents"]["antigravity"].update({
            "enabled": True,
            "capabilities": ["code.modify", "test.write"],
        })
        self._write(self.runtime, runtime)
        settings = Settings(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_config=self.runtime,
            plugin_root=self.root / "plugins",
        )

        with self.assertRaisesRegex(
            AgentPolicyCompatibilityError, "runtime_agent_policy_incompatible"
        ):
            create_service(settings, auto_vcs=False)
        self.assertFalse((self.root / "projects").exists())

    def test_desktop_baseline_accepts_restrictive_override_and_disables_fallback(self):
        desktop_payload = json.loads(
            default_agent_config_path().read_text(encoding="utf-8")
        )
        desktop_payload["agents"]["claude-code"]["fallback"] = []
        desktop_payload["agents"]["claude-code"]["fallback_on"] = []
        override_path = self.root / "desktop-agents-override.json"
        self._write(override_path, desktop_payload)

        settings = Settings.from_environment(
            {
                "VIRTUOSO_PROJECTS_ROOT": str(self.root / "projects"),
                "VIRTUOSO_PLUGIN_ROOT": str(self.root / "plugins"),
                "VIRTUOSO_AGENT_CONFIG": str(override_path),
                "VIRTUOSO_AGENT_POLICY_BASELINE": "desktop",
            }
        )
        service = create_service(settings, auto_vcs=False)
        claude = next(
            item
            for item in service.agent_registry.definitions()
            if item.key == "claude-code"
        )
        self.assertEqual(list(claude.fallback), [])
        self.assertEqual(list(claude.fallback_on), [])
        self.assertEqual(
            settings.sanitized_summary()["agent_policy_baseline"], "desktop"
        )
        self.assertEqual(
            service.system_config_summary["agent_policy_baseline"], "desktop"
        )

    def test_desktop_baseline_rejects_expansions_and_executable_changes(self):
        base_payload = json.loads(
            default_agent_config_path().read_text(encoding="utf-8")
        )
        cases = {
            # Codex is off in the desktop policy since #207; turning it on
            # widens the policy. Antigravity is on but may never claim a shell.
            "enabled_expansion": lambda payload: payload["agents"]["codex"].update(
                {"enabled": True}
            ),
            "antigravity_shell_expansion": lambda payload: payload["agents"]["antigravity"][
                "capabilities"
            ].append("shell.execute"),
            "capability_expansion": lambda payload: payload["agents"]["codex"][
                "capabilities"
            ].append("research.perform"),
            "fallback_expansion": lambda payload: payload["agents"]["codex"].update(
                {"fallback": ["claude-code"]}
            ),
            "executable_change": lambda payload: payload["agents"]["codex"].update(
                {"executable": "/tmp/codex"}
            ),
        }
        for name, mutate in cases.items():
            with self.subTest(name=name):
                payload = json.loads(json.dumps(base_payload))
                mutate(payload)
                override_path = self.root / f"desktop-{name}.json"
                projects_dir = self.root / f"projects-{name}"
                self._write(override_path, payload)
                settings = Settings.from_environment(
                    {
                        "VIRTUOSO_PROJECTS_ROOT": str(projects_dir),
                        "VIRTUOSO_PLUGIN_ROOT": str(self.root / "plugins"),
                        "VIRTUOSO_AGENT_CONFIG": str(override_path),
                        "VIRTUOSO_AGENT_POLICY_BASELINE": "desktop",
                    }
                )
                with self.assertRaisesRegex(
                    AgentPolicyCompatibilityError, "runtime_agent_policy_incompatible"
                ):
                    create_service(settings, auto_vcs=False)
                self.assertFalse(projects_dir.exists())

    def test_default_pilot_baseline_still_rejects_external_desktop_copy(self):
        desktop_payload = json.loads(
            default_agent_config_path().read_text(encoding="utf-8")
        )
        override_path = self.root / "desktop-copy-under-pilot.json"
        projects_dir = self.root / "projects-pilot-reject"
        self._write(override_path, desktop_payload)

        settings = Settings.from_environment(
            {
                "VIRTUOSO_PROJECTS_ROOT": str(projects_dir),
                "VIRTUOSO_PLUGIN_ROOT": str(self.root / "plugins"),
                "VIRTUOSO_AGENT_CONFIG": str(override_path),
            }
        )
        self.assertEqual(settings.agent_policy_baseline, "pilot")
        self.assertEqual(
            settings.sanitized_summary()["agent_policy_baseline"], "pilot"
        )
        # The desktop copy still breaks the pilot's executable contract, and
        # since #207 it also enables Antigravity, which the pilot never allows.
        with self.assertRaisesRegex(
            AgentPolicyCompatibilityError,
            "agent_enabled_expansion.*executable_contract_changed",
        ):
            create_service(settings, auto_vcs=False)
        self.assertFalse(projects_dir.exists())

    def test_invalid_agent_policy_baseline_fails_closed(self):
        with self.assertRaisesRegex(
            ConfigurationError, "VIRTUOSO_AGENT_POLICY_BASELINE"
        ):
            Settings.from_environment(
                {"VIRTUOSO_AGENT_POLICY_BASELINE": "custom"}
            )
        with self.assertRaises(ValueError):
            resolve_release_agent_policy_path("custom")


if __name__ == "__main__":
    unittest.main()
