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
    "test_pilot_deployment.py",
    "test_pilot_deploy_orchestrator.py",
    "test_agent_run_homes.py",
    "test_agent_spawn_environment.py",
    "test_untrusted_files.py",
    "test_worktree_reads_toctou.py",
    "test_agent_channel_file.py",
    "test_git_hardening.py",
    "test_git_command_usage.py",
    "test_agent_box.py",
    "test_agent_network.py",
    "test_agent_box_runs.py",
    "test_agent_box_tools.py",
    "test_agent_box_git.py",
)


def suite(root: Path) -> unittest.TestSuite:
    loader = unittest.TestLoader()
    selected = unittest.TestSuite()
    seen = set()
    for pattern in PATTERNS:
        discovered = loader.discover(str(root / "tests"), pattern=pattern)
        expected_module = Path(pattern).stem
        for test in _flatten(discovered):
            # unittest also collects TestCase classes imported into a selected
            # module. Their inherited coverage remains on the local subclass;
            # do not count the imported class as a second test execution.
            if test.__class__.__module__ != expected_module:
                continue
            if test.id() not in seen:
                seen.add(test.id())
                selected.addTest(test)
    return selected


def _flatten(value):
    for item in value:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    result = unittest.TextTestRunner(verbosity=2).run(suite(root))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
