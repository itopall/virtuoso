#!/usr/bin/env python3
"""Run the curated cross-cutting safety suite; the full suite remains authoritative."""

from pathlib import Path
import sys
import unittest


PATTERNS = (
    "test_production_readiness.py",
    "test_authorization.py",
    "test_advisory_reviewer.py",
    "test_reviews_snapshot.py",
    "test_publish.py",
    "test_plan_publish.py",
    "test_plan_evolution.py",
    "test_controlled_delegation.py",
    "test_remote_delivery.py",
    "test_project_policy.py",
    "test_observability.py",
    "test_requirements.py",
    "test_worktree_execution.py",
)


def suite(root: Path) -> unittest.TestSuite:
    loader = unittest.TestLoader()
    selected = unittest.TestSuite()
    for pattern in PATTERNS:
        selected.addTests(loader.discover(str(root / "tests"), pattern=pattern))
    return selected


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    result = unittest.TextTestRunner(verbosity=2).run(suite(root))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
