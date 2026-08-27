import tempfile
import threading
import unittest
from pathlib import Path

from virtuoso.storage.project_store import (
    LegacyStateConflictError,
    ProjectBoundaryError,
    ProjectStore,
)


class ProjectStoreTests(unittest.TestCase):
    def test_legacy_memory_manager_is_a_project_store(self):
        from orchestrator import MemoryManager

        with tempfile.TemporaryDirectory() as directory:
            memory = MemoryManager(directory)
            self.assertIsInstance(memory, ProjectStore)

    def test_initialization_creates_contract_and_preserves_existing_context(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "projects"
            context = root / "demo" / ".ai" / "CONTEXT.md"
            context.parent.mkdir(parents=True)
            context.write_text("keep me\n", encoding="utf-8")

            store = ProjectStore.from_name(root, "demo")

            self.assertEqual(context.read_text(encoding="utf-8"), "keep me\n")
            self.assertTrue(store.meta_path.is_file())
            self.assertTrue(store.decisions_dir.is_dir())

    def test_project_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "projects"
            with self.assertRaises(ProjectBoundaryError):
                ProjectStore.from_name(root, "../escape")
            with self.assertRaises(ProjectBoundaryError):
                ProjectStore(root.parent / "escape", allowed_root=root)

    def test_asset_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ProjectStore.from_name(Path(directory), "demo")
            with self.assertRaises(ProjectBoundaryError):
                store.resolve_asset("../secret")

    def test_snapshot_excludes_assets_and_locks(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ProjectStore.from_name(Path(directory), "demo")
            asset = store.resolve_asset("private.bin")
            asset.write_bytes(b"private")
            lock = store.ai_dir / "locks" / "project.lock"
            lock.parent.mkdir()
            lock.write_text("runtime", encoding="utf-8")

            paths = store.coordination_snapshot_paths()

            self.assertIn(store.meta_path, paths)
            self.assertNotIn(asset, paths)
            self.assertNotIn(lock, paths)

    def test_project_authored_inputs_and_runtime_state_have_distinct_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "projects"
            store = ProjectStore.from_name(root, "demo")

            self.assertEqual(store.project_ai_dir, root / "demo" / ".ai")
            self.assertEqual(
                store.state_dir, root / ".virtuoso" / "projects" / "demo"
            )
            self.assertTrue(store.tasks_dir.is_relative_to(store.state_dir))
            self.assertFalse(store.tasks_dir.is_relative_to(store.project_path))
            self.assertTrue(store.context_path.is_relative_to(store.project_path))
            self.assertFalse(store.meta_path.is_relative_to(store.project_path))

    def test_legacy_runtime_state_is_copied_once_without_source_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "projects"
            legacy = root / "demo" / ".ai"
            task = legacy / "tasks" / "task_legacy" / "task.md"
            task.parent.mkdir(parents=True)
            task.write_text("legacy task\n", encoding="utf-8")
            handoff = legacy / "handoff.md"
            handoff.write_text("legacy handoff\n", encoding="utf-8")
            log = legacy / "log.jsonl"
            log.write_text('{"event":"legacy"}\n', encoding="utf-8")
            before = {path: path.read_bytes() for path in (task, handoff, log)}

            first = ProjectStore.from_name(root, "demo")
            manifest = first.legacy_adoption_path.read_bytes()
            first.update_handoff("worker", "new runtime record")
            second = ProjectStore.from_name(root, "demo")

            self.assertEqual(second.legacy_adoption_path.read_bytes(), manifest)
            self.assertEqual(
                (second.tasks_dir / "task_legacy" / "task.md").read_text(),
                "legacy task\n",
            )
            self.assertIn("new runtime record", second.read_handoff())
            for path, content in before.items():
                self.assertEqual(path.read_bytes(), content)

    def test_conflicting_legacy_and_new_state_fails_without_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "projects"
            legacy = root / "demo" / ".ai" / "tasks" / "task_conflict"
            legacy.mkdir(parents=True)
            (legacy / "task.md").write_text("legacy\n", encoding="utf-8")
            current = (
                root / ".virtuoso" / "projects" / "demo" / "tasks" / "task_conflict"
            )
            current.mkdir(parents=True)
            target = current / "task.md"
            target.write_text("current\n", encoding="utf-8")

            with self.assertRaisesRegex(
                LegacyStateConflictError, "legacy_state_conflict:tasks/task_conflict/task.md"
            ):
                ProjectStore.from_name(root, "demo")

            self.assertEqual(target.read_text(), "current\n")
            self.assertEqual((legacy / "task.md").read_text(), "legacy\n")

    def test_state_symlink_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "projects"
            outside = Path(directory) / "outside"
            outside.mkdir()
            state_parent = root / ".virtuoso" / "projects"
            state_parent.mkdir(parents=True)
            (state_parent / "demo").symlink_to(outside, target_is_directory=True)

            with self.assertRaisesRegex(ProjectBoundaryError, "symlink|escapes"):
                ProjectStore.from_name(root, "demo")

    def test_concurrent_projects_keep_state_isolated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "projects"
            stores = {}

            def initialize(name):
                store = ProjectStore.from_name(root, name)
                (store.tasks_dir / f"{name}.txt").write_text(name, encoding="utf-8")
                stores[name] = store

            threads = [threading.Thread(target=initialize, args=(name,)) for name in ("a", "b")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual((stores["a"].tasks_dir / "a.txt").read_text(), "a")
            self.assertFalse((stores["a"].tasks_dir / "b.txt").exists())
            self.assertEqual((stores["b"].tasks_dir / "b.txt").read_text(), "b")
            self.assertFalse((stores["b"].tasks_dir / "a.txt").exists())


if __name__ == "__main__":
    unittest.main()
