"""The coordination-snapshot handler and handler-failure records (ANALYSIS.md N-6)."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from fakes import FakeAdapter
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.events import EventDispatcher
from virtuoso.core.models import Event, ExecutionResult
from virtuoso.core.task_service import CoordinationService
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.project_store import ProjectStore
from virtuoso.vcs.base import VCSResult
from virtuoso.vcs.git import GitAdapter


SNAPSHOT_HANDLER = "vcs:coordination-snapshot"


def _registry():
    definition = AgentDefinition(
        key="fake",
        adapter_path="tests.fakes:FakeAdapter",
        display_name="Fake",
        enabled=True,
        executable="fake",
        timeout_seconds=1,
    )
    registry = AgentRegistry([definition], default_agent="fake")
    registry.register_instance(
        definition, FakeAdapter("fake", [ExecutionResult(True, "fake", 0)])
    )
    return registry


def _handler_names(dispatcher, event_name):
    return [item.name for item in dispatcher._handlers.get(event_name, ())]


class CoordinationSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.repository = Path(self.temporary.name) / "virtuoso"
        self.repository.mkdir()
        subprocess.run(["git", "init"], cwd=self.repository, check=True, capture_output=True)
        # projects_root inside the repository, as with the default <repo>/projects.
        self.projects_root = self.repository / "projects"

    def tearDown(self):
        self.temporary.cleanup()

    def _service(self, *, ignore_state: bool):
        if ignore_state:
            (self.repository / ".gitignore").write_text("**/.virtuoso/\n", encoding="utf-8")
        self.vcs = GitAdapter.discover(self.repository)
        return CoordinationService(
            repository_root=self.repository,
            projects_root=self.projects_root,
            agent_registry=_registry(),
            vcs=self.vcs,
        )

    def test_git_adapter_reports_ignored_paths(self):
        (self.repository / ".gitignore").write_text("**/.virtuoso/\n", encoding="utf-8")
        adapter = GitAdapter.discover(self.repository)
        self.assertTrue(adapter.ignores_paths([self.projects_root / ".virtuoso" / "projects" / "x"]))
        self.assertFalse(adapter.ignores_paths([self.projects_root / "x"]))
        self.assertFalse(adapter.ignores_paths([Path(self.temporary.name) / "outside"]))

    def test_handler_is_not_registered_for_ignored_state_and_warns_once(self):
        service = self._service(ignore_state=True)
        self.vcs.commit = Mock(side_effect=AssertionError("ignored state reached git add"))
        with self.assertLogs("virtuoso.core.task_service", "WARNING") as logs:
            service.check_coordination_snapshots()
            first = service._dispatcher(ProjectStore.from_name(self.projects_root, "demo"))
            second = service._dispatcher(ProjectStore.from_name(self.projects_root, "other"))
        warnings = [line for line in logs.output if "Coordination snapshots disabled" in line]
        self.assertEqual(len(warnings), 1)
        self.assertNotIn(SNAPSHOT_HANDLER, _handler_names(first, "handoff.created"))
        self.assertNotIn(SNAPSHOT_HANDLER, _handler_names(second, "handoff.created"))

        submission = service.submit_task("inspect", project_name="demo")
        outcome = service.execute_task("demo", submission.task_id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        self.vcs.commit.assert_not_called()

    def test_handler_stays_registered_when_state_is_tracked(self):
        service = self._service(ignore_state=False)
        dispatcher = service._dispatcher(ProjectStore.from_name(self.projects_root, "demo"))
        self.assertIn(SNAPSHOT_HANDLER, _handler_names(dispatcher, "handoff.created"))

    def test_handler_failure_is_written_to_the_audit_log(self):
        service = self._service(ignore_state=False)
        self.vcs.commit = Mock(
            return_value=VCSResult(success=False, stderr="fatal: snapshot refused")
        )
        submission = service.submit_task("inspect", project_name="demo")
        outcome = service.execute_task("demo", submission.task_id)
        self.assertTrue(outcome.success, outcome.result.stderr)

        project = ProjectStore.from_name(self.projects_root, "demo")
        failures = [
            record
            for record in read_audit_log(project.log_path, project="demo")
            if record["event"] == "event.handler_failed"
        ]
        self.assertEqual(len(failures), 1)
        payload = failures[0]["payload"]
        self.assertEqual(payload["handler"], SNAPSHOT_HANDLER)
        self.assertEqual(payload["failed_event"], "handoff.created")
        self.assertIn("snapshot refused", payload["error"])
        self.assertEqual(failures[0]["task_id"], submission.task_id)


class DispatcherFailureRecorderTests(unittest.TestCase):
    def test_recorder_sees_failures_and_cannot_break_dispatch(self):
        seen = []

        def broken_recorder(event, handler, error):
            seen.append((handler, str(error)))
            raise OSError("disk full")

        dispatcher = EventDispatcher(on_handler_failure=broken_recorder)
        dispatcher.subscribe("x", Mock(side_effect=RuntimeError("boom")), name="bad")
        dispatcher.subscribe("x", Mock(return_value="ok"), name="good")
        with self.assertLogs("virtuoso.core.events", "ERROR"):
            results = dispatcher.emit(Event("x", "2026-09-25T00:00:00+00:00", "demo"))
        self.assertEqual([(r.handler, r.success) for r in results], [("bad", False), ("good", True)])
        self.assertEqual(seen, [("bad", "boom")])


if __name__ == "__main__":
    unittest.main()
