#!/usr/bin/env python3
"""Run five offline fake-provider pilot evidence groups."""

import argparse
import json
import sys
import time
import unittest
from pathlib import Path


GROUPS = {
    "clean_pilot": (
        "test_pilot_deployment.PilotDeploymentTests.test_pilot_preflight_healthy_fake_host_passes",
        "test_smoke.ApplicationSmokeTests.test_review_accept_snapshot_smoke",
        "test_pilot_deployment.PilotDeploymentTests.test_pilot_quiescent_backup_verify_and_empty_restore",
    ),
    "dag_pilot": (
        "test_planner_dag.PlannerDagTests.test_review_gate_simple_dag_and_no_auto_publish",
    ),
    "delegation_pilot": (
        "test_controlled_delegation.ControlledDelegationTests.test_research_delegation_continuation_smoke",
    ),
    "recovery": (
        "test_controlled_delegation.ControlledDelegationTests.test_journal_recovers_exact_task_and_quarantines_conflict",
        "test_smoke.ApplicationSmokeTests.test_terminal_outbox_is_reconciled_after_restart",
        "test_production_readiness.ProductionReadinessInvariantTests.test_inv_support_bundle_is_sanitized_bounded_fingerprinted_and_has_no_source",
    ),
    "remote_disabled": (
        "test_remote_delivery.RemoteDeliveryTests.test_disabled_feature_allowlist_and_ref_validation_fail_closed",
        "test_pilot_deployment.PilotDeploymentTests.test_pilot_remote_provider_absence_is_irrelevant_while_remote_disabled",
    ),
}


def _flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


def selected_suite(root: Path, groups=None):
    discovered = unittest.TestLoader().discover(str(root / "tests"), pattern="test_*.py")
    by_id = {test.id(): test for test in _flatten(discovered)}
    names = tuple(groups or GROUPS)
    wanted = tuple(test_id for name in names for test_id in GROUPS[name])
    missing = sorted(set(wanted) - set(by_id))
    if missing:
        raise RuntimeError("Missing pilot smoke tests: " + ", ".join(missing))
    return unittest.TestSuite(by_id[test_id] for test_id in wanted)


def run(groups=None, *, verbosity=2):
    root = Path(__file__).resolve().parents[1]
    started = time.monotonic()
    result = unittest.TextTestRunner(verbosity=verbosity).run(selected_suite(root, groups))
    return {
        "schema_version": 1,
        "groups": list(groups or GROUPS),
        "tests_run": result.testsRun,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "skipped": len(result.skipped),
        "duration_seconds": round(time.monotonic() - started, 6),
        "passed": result.wasSuccessful(),
        "network_used": False,
        "real_llm_used": False,
        "remote_mutation_used": False,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    result = run()
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
