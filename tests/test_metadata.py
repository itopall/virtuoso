import json
import tempfile
import unittest
from pathlib import Path

from virtuoso.storage.metadata import detect_schema_version, ensure_metadata


class MetadataTests(unittest.TestCase):
    def test_legacy_project_is_v0_and_markdown_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "legacy"
            ai_dir = project / ".ai"
            ai_dir.mkdir(parents=True)
            context = ai_dir / "CONTEXT.md"
            context.write_text("legacy context\n", encoding="utf-8")

            self.assertEqual(detect_schema_version(project), 0)
            metadata = ensure_metadata(project)

            self.assertEqual(metadata["schema_version"], 1)
            self.assertEqual(context.read_text(encoding="utf-8"), "legacy context\n")
            self.assertEqual(detect_schema_version(project), 1)

    def test_existing_metadata_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "existing"
            ai_dir = project / ".ai"
            ai_dir.mkdir(parents=True)
            expected = {
                "schema_version": 1,
                "project_id": "fixed",
                "created_at": "then",
                "coordination_version": "1",
            }
            (ai_dir / "meta.json").write_text(
                json.dumps(expected), encoding="utf-8"
            )

            self.assertEqual(ensure_metadata(project), expected)


if __name__ == "__main__":
    unittest.main()
