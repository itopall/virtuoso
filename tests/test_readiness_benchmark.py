import importlib.util
import unittest
from pathlib import Path


class ReadinessBenchmarkTests(unittest.TestCase):
    def test_synthetic_benchmark_is_bounded_and_reports_all_scenarios(self):
        path = Path("scripts/benchmark_readiness.py")
        spec = importlib.util.spec_from_file_location("readiness_benchmark", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        report = module.run_benchmarks()
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(set(report["measurements_ms"]), {
            "create_1_task", "create_100_tasks",
            "paginate_1000_timeline_records", "validate_20_node_dag",
            "validate_20_artifact_manifest",
        })
        self.assertTrue(all(value >= 0 for value in report["measurements_ms"].values()))
        self.assertEqual(report["observed_counts"]["stored_tasks"], 101)
        self.assertEqual(report["observed_counts"]["timeline_page_items"], 100)
        self.assertEqual(report["observed_counts"]["validated_nodes"], 20)
        self.assertEqual(report["observed_counts"]["validated_artifacts"], 20)
        self.assertIn("not a throughput SLA", report["claim"])


if __name__ == "__main__":
    unittest.main()
