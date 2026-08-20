#!/usr/bin/env python3
"""Run named end-to-end readiness evidence groups without duplicating tests."""

from pathlib import Path
import sys
import unittest


GROUPS = {
    "clean_install": (
        "test_production_readiness.ProductionReadinessInvariantTests.test_inv_safe_fresh_install_defaults_and_health_html_escape",
        "test_production_readiness.ProductionReadinessInvariantTests.test_inv_system_health_is_read_only_bounded_and_local",
    ),
    "strict_project": (
        "test_project_policy.ProjectPolicyTests.test_strict_review_requires_advisory_and_disables_second_opinion",
        "test_project_policy.ProjectPolicyTests.test_attempt_policy_freeze_plan_binding_and_policy_change_smoke",
    ),
    "crash_recovery": (
        "test_outbox.EventOutboxTests.test_audit_append_then_crash_before_delivered_flag_is_deduplicated",
        "test_plan_evolution.PlanEvolutionTests.test_superseded_scheduler_and_idempotent_crash_reconciliation",
        "test_project_policy.ProjectPolicyTests.test_activation_crash_reconciles_exact_forward_records",
        "test_controlled_delegation.ControlledDelegationTests.test_journal_recovers_exact_task_and_quarantines_conflict",
        "test_remote_delivery.RemoteDeliveryTests.test_push_crash_reconciliation_observes_without_second_push",
    ),
    "security": (
        "test_authorization.AuthorizationModelTests.test_agent_is_denied_operator_decisions_even_if_policy_is_misconfigured",
        "test_remote_delivery.RemoteDeliveryTests.test_agent_push_is_hard_denied_even_if_granted",
        "test_remote_delivery.RemoteDeliveryTests.test_git_provider_has_no_force_or_target_push_path",
        "test_project_store.ProjectStoreTests.test_project_traversal_is_rejected",
        "test_project_policy.ProjectPolicyTests.test_safety_relaxation_negative_smoke_unknown_and_hard_data_fail_closed",
    ),
    "support_bundle": (
        "test_production_readiness.ProductionReadinessInvariantTests.test_inv_support_bundle_is_sanitized_bounded_fingerprinted_and_has_no_source",
        "test_production_readiness.ProductionReadinessInvariantTests.test_inv_agent_support_export_is_hard_denied_even_if_role_grants_it",
    ),
}


def iter_tests(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from iter_tests(item)
        else:
            yield item


def selected_suite(root: Path):
    discovered = unittest.TestLoader().discover(str(root / "tests"), pattern="test_*.py")
    by_id = {test.id(): test for test in iter_tests(discovered)}
    wanted = tuple(test_id for values in GROUPS.values() for test_id in values)
    missing = sorted(set(wanted) - set(by_id))
    if missing:
        raise RuntimeError("Missing readiness smoke tests: " + ", ".join(missing))
    return unittest.TestSuite(by_id[test_id] for test_id in wanted)


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    for name, values in GROUPS.items():
        print(f"{name}: {len(values)} test(s)")
    result = unittest.TextTestRunner(verbosity=2).run(selected_suite(root))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
