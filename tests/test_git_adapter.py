import subprocess
import tempfile
import unittest
from pathlib import Path

from virtuoso.vcs.git import GitAdapter


def git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments],
        cwd=repository,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return result.stdout.strip()


class GitAdapterTests(unittest.TestCase):
    def test_commit_does_not_include_unrelated_staged_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            git(repository, "init")
            git(repository, "config", "user.name", "Virtuoso Test")
            git(repository, "config", "user.email", "virtuoso@test.invalid")
            unrelated = repository / "unrelated.txt"
            unrelated.write_text("baseline\n", encoding="utf-8")
            git(repository, "add", "unrelated.txt")
            git(repository, "commit", "-m", "baseline")

            unrelated.write_text("staged user work\n", encoding="utf-8")
            git(repository, "add", "unrelated.txt")
            ai_dir = repository / ".ai"
            ai_dir.mkdir()
            (ai_dir / "state.json").write_text("{}\n", encoding="utf-8")

            adapter = GitAdapter.discover(repository)
            result = adapter.commit("coordination snapshot", [ai_dir])

            self.assertTrue(result.success, result.stderr)
            self.assertTrue(result.changed)
            committed_names = git(
                repository, "show", "--pretty=format:", "--name-only", "HEAD"
            ).splitlines()
            self.assertIn(".ai/state.json", committed_names)
            self.assertNotIn("unrelated.txt", committed_names)
            self.assertEqual(
                git(repository, "diff", "--cached", "--name-only"),
                "unrelated.txt",
            )

    def test_commit_rejects_path_outside_repository(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as outside:
            repository = Path(directory)
            git(repository, "init")
            adapter = GitAdapter.discover(repository)
            self.assertTrue(adapter.contains_paths([repository]))
            self.assertFalse(adapter.contains_paths([Path(outside)]))
            with self.assertRaises(ValueError):
                adapter.commit("invalid", [Path(outside)])


if __name__ == "__main__":
    unittest.main()
