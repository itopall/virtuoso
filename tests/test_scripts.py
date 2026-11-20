import json
import sys
import tempfile
import unittest
from pathlib import Path

from virtuoso.core.events import EventDispatcher
from virtuoso.core.models import Event
from virtuoso.scripts.registry import ManifestError, ScriptManifest, ScriptRegistry
from virtuoso.scripts.runner import ScriptRunner


def write_manifest(plugin: Path, **overrides):
    plugin.mkdir(parents=True)
    payload = {
        "name": plugin.name,
        "version": "1.0",
        "entrypoint": [sys.executable, "-c", "print('ok')"],
        "events": ["task.completed"],
        "timeout_seconds": 1,
        "failure_policy": "continue",
        "working_directory": "plugin",
        "idempotent": True,
    }
    payload.update(overrides)
    (plugin / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")


class ScriptPluginTests(unittest.TestCase):
    def test_registry_discovers_valid_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_manifest(root / "example")
            registry = ScriptRegistry([root])
            self.assertIn("example", registry.discover())

    def test_invalid_manifest_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plugin = root / "broken"
            plugin.mkdir()
            (plugin / "manifest.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ManifestError, "missing"):
                ScriptRegistry([root]).discover()

    def test_duplicate_name_is_rejected(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            write_manifest(Path(first) / "a", name="duplicate")
            write_manifest(Path(second) / "b", name="duplicate")
            with self.assertRaisesRegex(ManifestError, "Duplicate"):
                ScriptRegistry([Path(first), Path(second)]).discover()

    def test_runner_captures_output_and_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plugin = root / "runner"
            write_manifest(plugin)
            manifest = ScriptManifest.from_file(plugin / "manifest.json")
            event = Event("task.completed", "now", "demo")
            runner = ScriptRunner()

            success = runner.run(
                manifest, event, project_path=root, repository_path=root
            )
            self.assertTrue(success.success)
            self.assertEqual(success.stdout.strip(), "ok")

            write_manifest(
                root / "timeout",
                entrypoint=[sys.executable, "-c", "import time; time.sleep(2)"],
                timeout_seconds=0.05,
            )
            timeout_manifest = ScriptManifest.from_file(
                root / "timeout" / "manifest.json"
            )
            timed_out = runner.run(
                timeout_manifest, event, project_path=root, repository_path=root
            )
            self.assertFalse(timed_out.success)
            self.assertEqual(timed_out.error_type, "timeout")

    def test_discovered_script_is_invoked_by_event(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_manifest(root / "hook")
            registry = ScriptRegistry([root])
            registry.discover()
            dispatcher = EventDispatcher()
            registry.subscribe_all(
                dispatcher,
                ScriptRunner(),
                project_path=root,
                repository_path=root,
            )

            results = dispatcher.emit(Event("task.completed", "now", "demo"))

            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].success)
            self.assertTrue(results[0].value.success)

    def test_plugin_environment_contains_stable_event_id(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plugin = root / "event-context"
            write_manifest(
                plugin,
                entrypoint=[
                    sys.executable,
                    "-c",
                    "import json,os;print(json.loads(os.environ['VIRTUOSO_EVENT_JSON'])['event_id'])",
                ],
            )
            manifest = ScriptManifest.from_file(plugin / "manifest.json")
            event = Event(
                "task.completed",
                "now",
                "demo",
                event_id="event_stable_for_plugin",
            )

            result = ScriptRunner().run(
                manifest, event, project_path=root, repository_path=root
            )

            self.assertTrue(result.success)
            self.assertEqual(result.stdout.strip(), event.event_id)

    def test_task_workspace_working_directory_is_explicit_and_contained(self):
        with tempfile.TemporaryDirectory() as directory:
            projects = Path(directory) / "projects"
            canonical = projects / "demo"
            workspace = projects / ".virtuoso" / "worktrees" / "demo" / "task"
            canonical.mkdir(parents=True)
            workspace.mkdir(parents=True)
            plugin = Path(directory) / "plugins" / "workspace"
            write_manifest(
                plugin,
                working_directory="task_workspace",
                entrypoint=[sys.executable, "-c", "import os;print(os.getcwd())"],
            )
            manifest = ScriptManifest.from_file(plugin / "manifest.json")
            runner = ScriptRunner()
            event = Event(
                "task.completed",
                "now",
                "demo",
                payload={
                    "workspace_path": workspace.relative_to(projects).as_posix()
                },
            )

            result = runner.run(
                manifest,
                event,
                project_path=canonical,
                repository_path=Path(directory),
            )
            escaped = runner.run(
                manifest,
                Event(
                    "task.completed",
                    "now",
                    "demo",
                    payload={"workspace_path": "../../outside"},
                ),
                project_path=canonical,
                repository_path=Path(directory),
            )

            self.assertTrue(result.success)
            self.assertEqual(Path(result.stdout.strip()), workspace.resolve())
            self.assertFalse(escaped.success)
            self.assertEqual(escaped.error_type, "workspace_invalid")

    def test_failed_script_preserves_bounded_stderr_with_error_type(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_manifest(
                root / "short_err",
                entrypoint=[
                    sys.executable,
                    "-c",
                    "import sys; sys.stderr.write('missing run.py\\x00\\n'); raise SystemExit(2)",
                ],
            )
            write_manifest(
                root / "long_err",
                entrypoint=[
                    sys.executable,
                    "-c",
                    "import sys; sys.stderr.write('E' * 700); raise SystemExit(2)",
                ],
            )
            registry = ScriptRegistry([root])
            registry.discover()
            dispatcher = EventDispatcher()
            registry.subscribe_all(
                dispatcher,
                ScriptRunner(),
                project_path=root,
                repository_path=root,
            )

            results = dispatcher.emit(Event("task.completed", "now", "demo"))
            by_handler = {item.handler: item for item in results}

            short_result = by_handler["script:short_err"]
            self.assertFalse(short_result.success)
            self.assertIsNotNone(short_result.error)
            self.assertIn("nonzero_exit", short_result.error)
            self.assertIn("missing run.py", short_result.error)
            self.assertNotIn("\x00", short_result.error)

            long_result = by_handler["script:long_err"]
            self.assertFalse(long_result.success)
            self.assertIsNotNone(long_result.error)
            self.assertIn("nonzero_exit", long_result.error)
            self.assertTrue(long_result.error.endswith("..."))
            self.assertLessEqual(
                len(long_result.error),
                len("Script long_err failed: nonzero_exit: ") + 503,
            )


if __name__ == "__main__":
    unittest.main()
