"""Issue #89: accepted read-only no-change task worktrees must be classifiable for cleanup.

After #67 such tasks never get a publish record, so cleanup used to leave their
worktrees as ``cleanup_history_not_terminal`` forever.
"""

import json
import unittest
from unittest import mock

from test_read_only_publish import ReadOnlyPublishFixture

from virtuoso.core.models import (
    CleanupPlanStatus,
    PublishStatus,
    RetentionPolicy,
    RetentionRule,
)
from virtuoso.storage.retention import (
    RETENTION_CATEGORIES,
    RetentionConfigurationError,
    load_retention_policy,
    preserve_all_retention_policy,
)
from virtuoso.storage.workspace_store import WorkspaceStore

CATEGORY = "accepted_read_only_task_workspace"


def _policy(**enabled):
    rules = {
        name: RetentionRule(bool(enabled.get(name, False)), 0)
        for name in RETENTION_CATEGORIES
    }
    return RetentionPolicy(1, False, rules, "cleanup-read-only-test-v1")


class AcceptedReadOnlyCleanupTests(ReadOnlyPublishFixture):
    def use_policy(self, policy):
        cleanup = self.service.cleanup_service
        assert cleanup is not None
        cleanup.policy = policy

    def candidate(self, task_id):
        workspace = self.service.get_task("demo", task_id).workspaces[-1]
        candidates = self.service.discover_cleanup_candidates(
            "demo", principal=self.principal
        )
        return workspace, next(
            item for item in candidates if item.resource_id == workspace.workspace_id
        )

    def test_category_is_a_known_retention_category(self):
        self.assertIn(CATEGORY, RETENTION_CATEGORIES)

    def test_accepted_read_only_worktree_is_cleanable_when_policy_allows(self):
        self.use_policy(_policy(**{CATEGORY: True}))
        task_id = self.run_and_review(read_only=True, decision="accepted")
        workspace, candidate = self.candidate(task_id)
        self.assertEqual(candidate.category, CATEGORY)
        self.assertTrue(candidate.eligible)
        self.assertEqual(candidate.reason, "retention_eligible")

        plan = self.service.create_cleanup_plan(
            "demo", principal=self.principal, candidate_ids=[candidate.candidate_id]
        )
        self.assertEqual(plan.status, CleanupPlanStatus.READY)
        executed = self.service.execute_cleanup_plan(
            "demo", plan.plan_id, principal=self.principal
        )
        self.assertEqual(executed.status, CleanupPlanStatus.EXECUTED)
        self.assertFalse(self.worktrees.workspace_path(workspace).exists())
        durable = WorkspaceStore(self.project).get(task_id, workspace.workspace_id)
        self.assertEqual(durable.cleanup_status, "removed")

    def test_accepted_read_only_worktree_is_preserved_by_preserve_all_policy(self):
        self.use_policy(preserve_all_retention_policy())
        task_id = self.run_and_review(read_only=True, decision="accepted")
        _, candidate = self.candidate(task_id)
        self.assertEqual(candidate.category, CATEGORY)
        self.assertFalse(candidate.eligible)
        self.assertEqual(candidate.reason, "retention_preserve_policy")

    def test_pre_67_failed_no_changes_publish_record_does_not_block_cleanup(self):
        self.use_policy(_policy(**{CATEGORY: True}))
        task_id = self.run_and_review(read_only=True, decision="accepted")
        # Reproduce the pre-#67 flow: proposal, then preflight fails as no-op.
        with mock.patch(
            "virtuoso.core.publish.is_read_only_no_changes", return_value=False
        ):
            proposal = self.service.create_publish_proposal(
                "demo", task_id, principal=self.principal
            )
        failed = self.service.run_publish_preflight(
            "demo", task_id, proposal.publish_id, principal=self.principal
        )
        self.assertEqual(failed.status, PublishStatus.FAILED)
        self.assertEqual(failed.failure_reason, "publish_no_changes")
        _, candidate = self.candidate(task_id)
        self.assertEqual(candidate.category, CATEGORY)
        self.assertTrue(candidate.eligible)

    def test_accepted_mutating_unpublished_worktree_stays_not_terminal(self):
        self.use_policy(_policy(**{CATEGORY: True}))
        task_id = self.run_and_review(read_only=False, decision="accepted")
        _, candidate = self.candidate(task_id)
        self.assertEqual(candidate.category, "preserved_task_workspace")
        self.assertFalse(candidate.eligible)
        self.assertEqual(candidate.reason, "cleanup_history_not_terminal")

    def test_read_only_capabilities_with_written_file_stay_not_terminal(self):
        self.use_policy(_policy(**{CATEGORY: True}))
        task_id = self.run_and_review(read_only=True, decision="accepted", write=True)
        _, candidate = self.candidate(task_id)
        self.assertEqual(candidate.category, "preserved_task_workspace")
        self.assertFalse(candidate.eligible)

    def test_accepted_review_for_other_snapshot_stays_not_terminal(self):
        self.use_policy(_policy(**{CATEGORY: True}))
        task_id = self.run_and_review(read_only=True, decision="accepted")
        review_path = sorted(
            (self._task_dir(task_id) / "reviews").glob("*.json")
        )[-1]
        self._patch_json(
            review_path, lambda data: data.__setitem__("snapshot_commit", "0" * 40)
        )
        _, candidate = self.candidate(task_id)
        self.assertEqual(candidate.category, "preserved_task_workspace")
        self.assertEqual(candidate.reason, "cleanup_history_not_terminal")

    def test_corrupt_run_history_is_metadata_corrupt(self):
        self.use_policy(_policy(**{CATEGORY: True}))
        task_id = self.run_and_review(read_only=True, decision="accepted")
        (self._task_dir(task_id) / "runs" / "run_corrupt.json").write_text(
            "{not-json", encoding="utf-8"
        )
        _, candidate = self.candidate(task_id)
        self.assertFalse(candidate.eligible)
        self.assertEqual(candidate.reason, "cleanup_metadata_corrupt")

    def test_corrupt_requirement_history_is_metadata_corrupt(self):
        self.use_policy(_policy(**{CATEGORY: True}))
        task_id = self.run_and_review(read_only=True, decision="accepted")
        (
            self._task_dir(task_id) / "requirements" / "requirement_corrupt.json"
        ).write_text("{not-json", encoding="utf-8")
        _, candidate = self.candidate(task_id)
        self.assertFalse(candidate.eligible)
        self.assertEqual(candidate.reason, "cleanup_metadata_corrupt")


class RetentionConfigCompatibilityTests(unittest.TestCase):
    def write(self, directory, categories):
        path = directory / "retention.json"
        path.write_text(json.dumps({
            "schema_version": 1,
            "auto_cleanup": False,
            "categories": categories,
        }), encoding="utf-8")
        return path

    def test_existing_config_without_new_category_loads_preserving_it(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as raw:
            older = {
                name: {"eligible": True, "min_age_seconds": 0}
                for name in RETENTION_CATEGORIES - {CATEGORY}
            }
            policy = load_retention_policy(self.write(Path(raw), older))
            self.assertEqual(policy.categories[CATEGORY], RetentionRule(False, 0))

    def test_unknown_or_other_missing_categories_still_fail_closed(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as raw:
            base = {
                name: {"eligible": False, "min_age_seconds": 0}
                for name in RETENTION_CATEGORIES
            }
            missing = dict(base)
            missing.pop("failed_workspace")
            with self.assertRaises(RetentionConfigurationError):
                load_retention_policy(self.write(Path(raw), missing))
            unknown = dict(base, surprise={"eligible": False, "min_age_seconds": 0})
            with self.assertRaises(RetentionConfigurationError):
                load_retention_policy(self.write(Path(raw), unknown))

    def test_shipped_config_lists_the_new_category_preserved(self):
        from pathlib import Path

        shipped = Path(__file__).resolve().parents[1] / "config" / "retention.json"
        policy = load_retention_policy(shipped)
        self.assertFalse(policy.categories[CATEGORY].eligible)
        raw = json.loads(shipped.read_text(encoding="utf-8"))
        self.assertIn(CATEGORY, raw["categories"])


if __name__ == "__main__":
    unittest.main()
