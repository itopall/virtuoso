"""P0c: agent-written channel files are read without following the agent's lead."""

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

import test_controlled_delegation as cd
from virtuoso.core.models import ExecutionResult
from virtuoso.storage.filesystem import UnsafeChannelFile, read_agent_channel_file


class ReadAgentChannelFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.uid = os.geteuid()

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, name, max_bytes=64, uid=None):
        return read_agent_channel_file(
            self.root / name, max_bytes=max_bytes, expected_uid=self.uid if uid is None else uid
        )

    def assertRefused(self, code, name, **kw):
        with self.assertRaises(UnsafeChannelFile) as caught:
            self.read(name, **kw)
        self.assertEqual(str(caught.exception), code)

    def test_missing_file_is_none(self):
        self.assertIsNone(self.read("absent"))

    def test_regular_file_is_read(self):
        (self.root / "m").write_bytes(b'{"a":1}')
        self.assertEqual(self.read("m"), b'{"a":1}')

    def test_exact_limit_is_accepted_and_one_more_byte_is_refused(self):
        (self.root / "ok").write_bytes(b"x" * 64)
        self.assertEqual(len(self.read("ok")), 64)
        (self.root / "big").write_bytes(b"x" * 65)
        self.assertRefused("channel_file_too_large", "big")

    def test_symlink_is_refused_even_to_a_readable_file(self):
        target = self.root / "secret"
        target.write_bytes(b'{"leak":true}')
        (self.root / "m").symlink_to(target)
        self.assertRefused("channel_file_symlink", "m")

    def test_dangling_symlink_is_refused_not_ignored(self):
        (self.root / "m").symlink_to(self.root / "nowhere")
        self.assertRefused("channel_file_symlink", "m")

    def test_hardlink_is_refused(self):
        (self.root / "orig").write_bytes(b"{}")
        os.link(self.root / "orig", self.root / "m")
        self.assertRefused("channel_file_hardlink", "m")

    def test_fifo_is_refused_without_blocking(self):
        os.mkfifo(self.root / "m")
        result = {}

        def attempt():
            try:
                self.read("m")
            except UnsafeChannelFile as error:
                result["code"] = str(error)

        worker = threading.Thread(target=attempt, daemon=True)
        worker.start()
        worker.join(5)
        self.assertFalse(worker.is_alive(), "reading a FIFO blocked")
        self.assertEqual(result.get("code"), "channel_file_not_regular")

    def test_directory_is_refused(self):
        (self.root / "m").mkdir()
        self.assertRefused("channel_file_not_regular", "m")

    def test_foreign_owner_is_refused(self):
        (self.root / "m").write_bytes(b"{}")
        self.assertRefused("channel_file_owner", "m", uid=self.uid + 1)


class FileReplacingAdapter(cd.DelegatingAdapter):
    """Parent agent that leaves a hostile delegation channel instead of a manifest."""

    def __init__(self, key, plant):
        super().__init__(key, "research")
        self.plant = plant

    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        root = Path(execution_path)
        (root / "parent-1.txt").write_text("parent work\n")
        self.plant(root / ".virtuoso-delegations.json")
        return ExecutionResult(True, self.key, 0, stdout="done")


class DelegationManifestIntakeTests(unittest.TestCase):
    setUp = cd.ControlledDelegationTests.setUp
    tearDown = cd.ControlledDelegationTests.tearDown
    _install = cd.ControlledDelegationTests._install
    _parent = cd.ControlledDelegationTests._parent

    def _run_with(self, plant):
        self._install("research")
        worker = self.service.agent_registry.get_definition("worker")
        self.service.agent_registry.register_instance(worker, FileReplacingAdapter("worker", plant))
        parent = self._parent()
        outcome = self.service.execute_task("demo", parent.task_id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        proposals = self.service.get_delegations("demo", parent.task_id, principal=self.operator)["delegations"]
        issues = [x["error"] for x in self.service.list_issues() if x["record_type"] == "delegation_manifest"]
        return proposals, issues

    def test_symlinked_manifest_creates_no_proposal(self):
        outside = self.root / "outside.json"
        outside.write_text(json.dumps(cd.delegation_manifest("research")))

        def plant(path):
            path.symlink_to(outside)

        proposals, issues = self._run_with(plant)
        self.assertEqual(proposals, [])
        self.assertIn("delegation_manifest_symlink", issues)
        self.assertTrue(outside.exists(), "the symlink target must not be removed")

    def test_hardlinked_manifest_creates_no_proposal(self):
        def plant(path):
            original = path.with_name("valid.json")
            original.write_text(json.dumps(cd.delegation_manifest("research")))
            os.link(original, path)

        proposals, issues = self._run_with(plant)
        self.assertEqual(proposals, [])
        self.assertIn("delegation_manifest_hardlink", issues)

    def test_oversized_manifest_creates_no_proposal(self):
        def plant(path):
            path.write_bytes(b" " * (64 * 1024 + 1))

        proposals, issues = self._run_with(plant)
        self.assertEqual(proposals, [])
        self.assertIn("delegation_manifest_too_large", issues)

    def test_foreign_owner_expectation_creates_no_proposal(self):
        self.service.agent_channel_owner_uid = os.geteuid() + 1

        def plant(path):
            path.write_text(json.dumps(cd.delegation_manifest("research")))

        proposals, issues = self._run_with(plant)
        self.assertEqual(proposals, [])
        self.assertIn("delegation_manifest_owner", issues)

    def test_valid_manifest_still_creates_a_proposal(self):
        def plant(path):
            path.write_text(json.dumps(cd.delegation_manifest("research")))

        proposals, issues = self._run_with(plant)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(issues, [])


if __name__ == "__main__":
    unittest.main()
