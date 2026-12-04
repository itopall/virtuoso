import json
import tempfile
import unittest
from pathlib import Path

from virtuoso.core.advisory_review import (
    AdvisoryReviewStatus,
    AdvisoryVerdict,
    FindingCategory,
    FindingSeverity,
    ReviewFinding,
    ReviewSuggestion,
)
from virtuoso.storage.advisory_review_store import AdvisoryReviewStore
from virtuoso.storage.project_store import ProjectStore


def make_suggestion(project, suggestion_id, findings=()):
    return ReviewSuggestion(
        1,
        suggestion_id,
        "task_1",
        project.project_name,
        "ws_1",
        "a" * 40,
        "reviewer",
        "1",
        AdvisoryReviewStatus.GENERATED,
        AdvisoryVerdict.LOOKS_GOOD,
        0.9,
        "ozet",
        tuple(findings),
        "2026-01-01T00:00:00Z",
        "sha256:" + "b" * 64,
        "event_1",
    )


class AdvisoryReviewStoreScanTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = ProjectStore.from_name(Path(self.temporary.name), "demo")
        self.store = AdvisoryReviewStore(self.project)
        self.good = self.store.create(make_suggestion(self.project, "review_suggestion_good"))
        self.directory = self.store._root("task_1")

    def write(self, name, payload):
        (self.directory / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")

    def assert_reported(self, name, expected):
        records, issues = self.store.scan("task_1")
        self.assertEqual([item.suggestion_id for item in records], [self.good.suggestion_id])
        self.assertEqual([item.path.stem for item in issues], [name])
        self.assertIn(expected, issues[0].error)

    def test_empty_object_is_reported_not_raised(self):
        self.write("review_suggestion_empty", {})
        self.assert_reported("review_suggestion_empty", "status")

    def test_non_object_json_is_reported_not_raised(self):
        self.write("review_suggestion_list", [])
        self.assert_reported("review_suggestion_list", "JSON object")

    def test_finding_missing_field_is_reported_not_raised(self):
        payload = self.good.to_dict()
        payload["suggestion_id"] = "review_suggestion_badfinding"
        finding = ReviewFinding(
            "finding_1", FindingSeverity.LOW, FindingCategory.CORRECTNESS, None, None, None, "t", "m", "a"
        ).to_dict()
        del finding["severity"]
        payload["findings"] = [finding]
        self.write("review_suggestion_badfinding", payload)
        self.assert_reported("review_suggestion_badfinding", "severity")

    def test_finding_not_an_object_is_reported_not_raised(self):
        payload = self.good.to_dict()
        payload["suggestion_id"] = "review_suggestion_badfinding"
        payload["findings"] = ["x"]
        self.write("review_suggestion_badfinding", payload)
        self.assert_reported("review_suggestion_badfinding", "JSON object")


if __name__ == "__main__":
    unittest.main()
