import tempfile
import unittest
from pathlib import Path

from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.configuration import Settings
from virtuoso.core.task_service import CoordinationService
from virtuoso.gateways.telegram import build_application
from virtuoso.gateways.web import create_app


class GatewayTests(unittest.TestCase):
    def settings(self, root: Path, **overrides):
        values = {
            "repository_root": root,
            "projects_root": root / "projects",
            "agent_config": default_agent_config_path(),
            "plugin_root": root / "plugins",
        }
        values.update(overrides)
        return Settings(**values)

    def service(self, root: Path):
        return CoordinationService(
            repository_root=root,
            projects_root=root / "projects",
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
        )

    def test_web_app_imports_with_dynamic_agents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = create_app(
                settings=self.settings(root), service=self.service(root)
            )
            paths = {route.path for route in app.routes}
            self.assertIn("/", paths)
            self.assertIn("/upload", paths)
            self.assertEqual(
                app.state.coordination.agent_registry.keys(),
                ["claude-code", "antigravity", "codex"],
            )

    def test_telegram_config_validation_is_controlled(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = self.settings(root)
            with self.assertRaisesRegex(RuntimeError, "TELEGRAM_BOT_TOKEN"):
                build_application(settings=settings, service=self.service(root))


if __name__ == "__main__":
    unittest.main()
