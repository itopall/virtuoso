"""Every git Virtuoso starts is built by virtuoso/git_command.py: no other
module writes a git argv or resolves its own git executable."""

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = "virtuoso/git_command.py"
# The desktop installer runs on the operator's own checkout of Virtuoso's
# source before Virtuoso exists on the host; it is not Virtuoso's git.
ARGV_EXCEPTIONS = {HELPER, "scripts/install_desktop_user.py"}
# Only checks that git exists (availability, version); they start no git
# against a repository.
WHICH_EXCEPTIONS = ARGV_EXCEPTIONS | {
    "virtuoso/pilot_operations.py", "virtuoso/core/observability_service.py",
}


def sources():
    for path in sorted((ROOT / "virtuoso").rglob("*.py")):
        yield path
    yield from sorted((ROOT / "scripts").glob("*.py"))
    if (ROOT / "server.py").exists():
        yield ROOT / "server.py"


def is_git(node) -> bool:
    return isinstance(node, ast.Constant) and node.value == "git"


class GitCommandUsageTests(unittest.TestCase):
    def test_no_git_argv_outside_the_helper(self):
        found = []
        for path in sources():
            relative = path.relative_to(ROOT).as_posix()
            if relative in ARGV_EXCEPTIONS:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
            for node in ast.walk(tree):
                if isinstance(node, (ast.List, ast.Tuple)) and node.elts and is_git(node.elts[0]):
                    found.append(f"{relative}:{node.lineno}")
        self.assertEqual(found, [], "git argv built outside virtuoso/git_command.py")

    def test_no_own_git_executable_lookup(self):
        found = []
        for path in sources():
            relative = path.relative_to(ROOT).as_posix()
            if relative in WHICH_EXCEPTIONS:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "which"
                    and node.args and is_git(node.args[0])
                ):
                    found.append(f"{relative}:{node.lineno}")
        self.assertEqual(found, [], "git resolved outside virtuoso/git_command.py")

    def test_the_scan_sees_a_violation(self):
        tree = ast.parse('subprocess.run(["git", "status"])')
        self.assertTrue(any(
            isinstance(node, ast.List) and is_git(node.elts[0]) for node in ast.walk(tree)
        ))


if __name__ == "__main__":
    unittest.main()
