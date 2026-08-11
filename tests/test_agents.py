import tempfile
import unittest
from pathlib import Path

from virtuoso.agents.antigravity import AntigravityAdapter
from virtuoso.agents.claude import ClaudeAdapter
from virtuoso.agents.codex import CodexAdapter
from virtuoso.agents.registry import AgentRegistry, default_agent_config_path


class AgentTests(unittest.TestCase):
    def test_default_registry_is_config_driven(self):
        registry = AgentRegistry.from_file(default_agent_config_path())
        self.assertEqual(
            registry.keys(), ["claude-code", "antigravity", "codex"]
        )
        self.assertIsInstance(registry.get("codex"), CodexAdapter)

    def test_commands_match_verified_noninteractive_help(self):
        claude = ClaudeAdapter("claude-code", "Claude", "claude", 1)
        agy = AntigravityAdapter("antigravity", "Agy", "agy", 1)
        codex = CodexAdapter("codex", "Codex", "codex", 1)
        self.assertEqual(
            claude.build_command("claude", "work", Path("/project")),
            ["claude", "--print", "--output-format", "text", "work"],
        )
        self.assertEqual(
            agy.build_command("agy", "work", Path("/project")),
            ["agy", "--output-format", "text", "--print", "work"],
        )
        self.assertEqual(
            codex.build_command("codex", "work", Path("/project")),
            [
                "codex",
                "exec",
                "--cd",
                "/project",
                "--color",
                "never",
                "work",
            ],
        )

    def test_unavailable_cli_does_not_raise(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            task = project / "task.md"
            task.write_text("work", encoding="utf-8")
            adapter = ClaudeAdapter(
                "missing", "Missing", "virtuoso-missing-executable", 1
            )
            result = adapter.execute(task, project)
            self.assertEqual(result.error_type, "unavailable")

    def test_task_outside_project_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            outside = root / "outside.md"
            outside.write_text("secret", encoding="utf-8")
            adapter = ClaudeAdapter("claude", "Claude", "claude", 1)
            result = adapter.execute(outside, project)
            self.assertEqual(result.error_type, "invalid_task_path")

    def test_project_relative_task_path_is_resolved_from_project(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            task = project / ".ai" / "tasks" / "legacy.md"
            task.parent.mkdir(parents=True)
            task.write_text("work", encoding="utf-8")
            adapter = ClaudeAdapter(
                "missing", "Missing", "virtuoso-missing-executable", 1
            )
            result = adapter.execute(Path(".ai/tasks/legacy.md"), project)
            self.assertEqual(result.error_type, "unavailable")


if __name__ == "__main__":
    unittest.main()
