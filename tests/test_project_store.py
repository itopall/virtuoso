import tempfile
import unittest
from pathlib import Path

from virtuoso.storage.project_store import ProjectBoundaryError, ProjectStore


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


if __name__ == "__main__":
    unittest.main()
