import json
import re
import unittest
from pathlib import Path


BENCHMARK_ROOT = Path(__file__).resolve().parent.parent / "benchmarks" / "virtuoso-vs-ordewell"
MANIFEST_PATH = BENCHMARK_ROOT / "manifest.json"
PRIVATE_HOME_PATTERN = re.compile(r"/home/[A-Za-z0-9._-]+")


class BenchmarkManifestTests(unittest.TestCase):
    def test_all_benchmark_json_files_are_valid(self):
        json_files = sorted(BENCHMARK_ROOT.rglob("*.json"))
        self.assertGreaterEqual(len(json_files), 6)
        for path in json_files:
            with self.subTest(path=str(path.relative_to(BENCHMARK_ROOT))):
                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertIsInstance(data, dict)

    def test_manifest_schema_and_unverifiable_provenance(self):
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

        required_keys = {
            "schema_version",
            "benchmark_id",
            "repository",
            "tracking_issue",
            "reproducible",
            "reproducibility_reason",
            "task",
            "starter_provenance",
            "toolchain_reported",
            "test_suites",
            "runs",
            "missing_artifacts",
            "evidence_references",
        }
        self.assertTrue(required_keys.issubset(manifest.keys()))
        self.assertEqual(manifest["benchmark_id"], "virtuoso-vs-ordewell-stock-reserve-2026-11-10")
        self.assertFalse(manifest["reproducible"])
        self.assertEqual(manifest["starter_provenance"]["availability"], "MISSING")
        self.assertEqual(manifest["task"]["prompt_availability"], "MISSING")

        self.assertTrue((BENCHMARK_ROOT / manifest["task"]["specification_ref"]).is_file())
        self.assertTrue((BENCHMARK_ROOT / manifest["starter_provenance"]["manifest_ref"]).is_file())

        self.assertEqual(len(manifest["runs"]), 2)
        for run in manifest["runs"]:
            self.assertEqual(run["evidence_status"], "REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS")
            self.assertEqual(run["snapshot_availability"], "MISSING")
            self.assertEqual(run["test_suite_availability"], "MISSING")
            self.assertTrue(run["results_url"].startswith("https://github.com/itopall/virtuoso/issues/13#issuecomment-"))

        for suite in manifest["test_suites"].values():
            self.assertEqual(suite["availability"], "MISSING")
            self.assertTrue((BENCHMARK_ROOT / suite["manifest_ref"]).is_file())

    def test_benchmark_files_contain_no_private_home_paths(self):
        for path in sorted(BENCHMARK_ROOT.rglob("*")):
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                self.assertIsNone(
                    PRIVATE_HOME_PATTERN.search(text),
                    f"Private home path found in {path.relative_to(BENCHMARK_ROOT)}",
                )


if __name__ == "__main__":
    unittest.main()
