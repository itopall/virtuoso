"""Ratchet: the pyright baseline may shrink, never grow.

The remaining pyright findings in virtuoso/ are suppressed line by line with
``# pyright: ignore[...]  # baseline`` comments (tracked in GitHub issue #31,
label ``risk``). New code must be type-clean, so the number of those comments
may only go down. When you remove some, lower MAX_PYRIGHT_IGNORES to match.
"""

from pathlib import Path
import unittest


MAX_PYRIGHT_IGNORES = 42
MARKER = "# pyright: ignore"
SOURCE_ROOT = Path(__file__).resolve().parent.parent / "virtuoso"


def count_pyright_ignores(root: Path = SOURCE_ROOT) -> dict:
    counts = {}
    for path in sorted(root.rglob("*.py")):
        found = path.read_text(encoding="utf-8").count(MARKER)
        if found:
            counts[str(path.relative_to(root.parent))] = found
    return counts


class PyrightIgnoreRatchetTests(unittest.TestCase):
    def test_source_root_exists(self):
        self.assertTrue(SOURCE_ROOT.is_dir(), SOURCE_ROOT)

    def test_pyright_ignore_count_does_not_grow(self):
        counts = count_pyright_ignores()
        total = sum(counts.values())
        detail = "\n".join(f"  {path}: {n}" for path, n in counts.items())
        self.assertLessEqual(
            total,
            MAX_PYRIGHT_IGNORES,
            f"{total} '{MARKER}' comments in virtuoso/ (ceiling {MAX_PYRIGHT_IGNORES}). "
            f"Fix the new pyright finding instead of suppressing it.\n{detail}",
        )


if __name__ == "__main__":
    unittest.main()
