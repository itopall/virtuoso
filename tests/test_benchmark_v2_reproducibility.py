"""Verification tests for V2 benchmark reproducibility fixtures, verifier, and fail-closed drivers."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent
BENCHMARK_ROOT = REPO_ROOT / "benchmarks" / "virtuoso-vs-ordewell"
MANIFEST_PATH = BENCHMARK_ROOT / "manifest.json"
PROVENANCE_PATH = BENCHMARK_ROOT / "specifications" / "provenance.json"
STARTER_DIR = BENCHMARK_ROOT / "starter" / "stock-reserve-service"
VERIFIER_PATH = BENCHMARK_ROOT / "verifier" / "verify_benchmark.py"
DRIVERS_DIR = BENCHMARK_ROOT / "drivers"

sys.path.insert(0, str(DRIVERS_DIR))
import metrics_collector  # noqa: E402
import ordewell_driver  # noqa: E402
import virtuoso_driver  # noqa: E402


SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"/home/[A-Za-z0-9._-]+"),
)


def _bwrap_supported() -> bool:
    if not shutil.which("bwrap"):
        return False
    probe = subprocess.run(
        [
            "bwrap",
            "--unshare-net",
            "--unshare-pid",
            "--unshare-ipc",
            "--ro-bind",
            "/usr",
            "/usr",
            "--ro-bind",
            "/bin",
            "/bin",
            "--ro-bind",
            "/lib",
            "/lib",
            "--ro-bind-try",
            "/lib64",
            "/lib64",
            "--",
            "/bin/true",
        ],
        capture_output=True,
        text=True,
        timeout=5.0,
    )
    return probe.returncode == 0


class BenchmarkV2ReproducibilityTests(unittest.TestCase):
    def test_v2_manifest_hashes_and_v1_v2_separation(self) -> None:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        provenance = json.loads(PROVENANCE_PATH.read_text(encoding="utf-8"))

        # V1 remains strictly unverifiable/non-reproducible
        self.assertFalse(manifest["reproducible"])
        self.assertTrue(manifest["v2_reproducible"])
        v2 = manifest["v2_benchmark"]
        self.assertEqual(v2["reconstruction_status"], "RECONSTRUCTED_V2")
        self.assertFalse(v2["equivalent_to_v1_artifacts"])
        self.assertEqual(v2["results"]["executed_runs"], [])

        # Starter tree SHA256 matches frozen manifest
        actual_starter_sha = virtuoso_driver.compute_tree_sha256(STARTER_DIR)
        self.assertEqual(actual_starter_sha, v2["starter"]["tree_sha256"])
        self.assertFalse(v2["starter"]["contains_solution"])

        # Spec & Prompt SHA256s match both manifest.json and provenance.json
        spec_sha = hashlib.sha256((BENCHMARK_ROOT / v2["specification"]["path"]).read_bytes()).hexdigest()
        self.assertEqual(spec_sha, v2["specification"]["sha256"])
        self.assertEqual(spec_sha, provenance["v2_reconstructed_prompts"]["specification_sha256"])

        for key, prov_key in (
            ("task1", "task1_domain_concurrency"),
            ("task2", "task2_http_api"),
            ("task3", "task3_integration_readme"),
        ):
            entry = v2["prompts"][key]
            actual = hashlib.sha256((BENCHMARK_ROOT / entry["path"]).read_bytes()).hexdigest()
            self.assertEqual(actual, entry["sha256"])
            self.assertEqual(actual, provenance["v2_reconstructed_prompts"][prov_key]["sha256"])

        # Verifier & Drivers SHA256s match manifest
        self.assertEqual(
            hashlib.sha256((BENCHMARK_ROOT / v2["verifier"]["entrypoint"]).read_bytes()).hexdigest(),
            v2["verifier"]["sha256"],
        )
        self.assertEqual(
            hashlib.sha256((BENCHMARK_ROOT / v2["verifier"]["self_test_reference_path"]).read_bytes()).hexdigest(),
            v2["verifier"]["self_test_reference_sha256"],
        )
        for info in v2["drivers"]["files"].values():
            actual = hashlib.sha256((BENCHMARK_ROOT / info["path"]).read_bytes()).hexdigest()
            self.assertEqual(actual, info["sha256"])

    def test_starter_smoke_tests_pass(self) -> None:
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        res = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
            cwd=str(STARTER_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=20.0,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def test_verifier_self_test_and_invalid_workspace_exit_code(self) -> None:
        res = subprocess.run(
            [sys.executable, "-B", str(VERIFIER_PATH), "--self-test"],
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["overall_status"], "PASS")

        bad = subprocess.run(
            [sys.executable, "-B", str(VERIFIER_PATH), "--workspace", "/nonexistent-v2-ws"],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        self.assertEqual(bad.returncode, 2)

    def test_allowlist_proxy_self_test(self) -> None:
        res = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "allowlist_proxy.py"), "--self-test"],
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["overall_status"], "PASS")

    def test_drivers_fail_closed_preflight_without_auth_or_git_2_38(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"OPENAI_API_KEY", "VIRTUOSO_BENCHMARK_AUTH_FILE", "ORDEWELL_BENCHMARK_AUTH_FILE"}
        }
        clean_env["PYTHONDONTWRITEBYTECODE"] = "1"

        v_res = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "virtuoso_driver.py"), "--preflight"],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        self.assertEqual(v_res.returncode, 1)
        v_payload = json.loads(v_res.stdout)
        self.assertEqual(v_payload["overall_status"], "BLOCKED")

        # Tampered starter SHA256 must fail closed even in --dry-run-only preflight
        bad_sha_res = subprocess.run(
            [
                sys.executable,
                "-B",
                str(DRIVERS_DIR / "virtuoso_driver.py"),
                "--preflight",
                "--dry-run-only",
                "--expected-starter-sha256",
                "0" * 64,
            ],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        self.assertEqual(bad_sha_res.returncode, 1)
        self.assertEqual(json.loads(bad_sha_res.stdout)["overall_status"], "BLOCKED")

        # Ordewell preflight must fail closed when git < 2.38 or ordewell CLI / auth missing
        o_res = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "ordewell_driver.py"), "--preflight"],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        self.assertEqual(o_res.returncode, 1)
        o_payload = json.loads(o_res.stdout)
        self.assertEqual(o_payload["overall_status"], "BLOCKED")

    def test_ordewell_stage_gate_guard_blocks_task2_auto_continuation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ordewell-gate-test-") as tmp:
            guard = ordewell_driver.StageGateGuard(Path(tmp) / "gate.json")
            ok_before, _ = guard.verify_can_enter_stage("task1")
            self.assertFalse(ok_before)
            guard.authorize_stage(stage="task1", operator_token="op-123", base_commit="abc")
            ok_t1, _ = guard.verify_can_enter_stage("task1")
            ok_t2, msg_t2 = guard.verify_can_enter_stage("task2")
            self.assertTrue(ok_t1)
            self.assertFalse(ok_t2)
            self.assertIn("BLOCKED", msg_t2)
            clean, violations = guard.audit_changed_files("task1", ["stock_reserve/models.py"])
            self.assertTrue(clean)
            self.assertEqual(violations, [])
            leak_ok, leak_files = guard.audit_changed_files("task1", ["stock_reserve/server.py"])
            self.assertFalse(leak_ok)
            self.assertEqual(leak_files, ["stock_reserve/server.py"])

    def test_metrics_collector_writes_valid_v2_jsonl(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v2-metrics-test-") as tmp:
            out = Path(tmp) / "metrics.jsonl"
            rec = metrics_collector.build_v2_metric_record(
                system="virtuoso",
                canonical=True,
                run_id="dryrun-1",
                task_key="domain_concurrency",
                starter_sha256="a" * 64,
                prompt_sha256="b" * 64,
                wall_clock_seconds=1.25,
                agent_active_seconds=0.5,
                human_decisions_count=2,
                retries_count=0,
                sandbox_verified=True,
                publish_authorized=False,
                verifier_summary={"passed": 11, "failed": 0, "not_applicable": 15},
            )
            metrics_collector.append_v2_metric(out, rec)
            parsed = json.loads(out.read_text(encoding="utf-8").strip())
            self.assertEqual(parsed["schema_version"], 2)
            self.assertEqual(parsed["benchmark_version"], "v2")

    @unittest.skipUnless(_bwrap_supported(), "bwrap unprivileged user namespaces unavailable in this runner")
    def test_bwrap_security_and_canonical_dry_runs(self) -> None:
        sec_res = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "preflight_security_check.py")],
            capture_output=True,
            text=True,
            timeout=20.0,
        )
        self.assertEqual(sec_res.returncode, 0, sec_res.stderr + sec_res.stdout)
        self.assertEqual(json.loads(sec_res.stdout)["overall_status"], "PASS")

        v_dry = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "virtuoso_driver.py"), "--dry-run"],
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        self.assertEqual(v_dry.returncode, 0, v_dry.stderr + v_dry.stdout)
        v_data = json.loads(v_dry.stdout)
        self.assertEqual(v_data["overall_status"], "CANONICAL_DRY_RUN_PASS")
        self.assertEqual(v_data["model_calls"], 0)
        self.assertEqual(v_data["canonical_records"]["review_status"], "pending")
        self.assertIsNone(v_data["canonical_records"]["review_decision"])

        o_dry = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "ordewell_driver.py"), "--dry-run"],
            capture_output=True,
            text=True,
            timeout=20.0,
        )
        self.assertEqual(o_dry.returncode, 0, o_dry.stderr + o_dry.stdout)
        o_data = json.loads(o_dry.stdout)
        self.assertEqual(o_data["overall_status"], "ORDEWELL_DRY_RUN_PASS")
        self.assertEqual(o_data["model_calls"], 0)
        self.assertTrue(o_data["stage_gate_guard"]["task2_auto_start_blocked"])

    def test_no_secrets_or_private_home_paths_in_benchmark_files(self) -> None:
        for path in sorted(BENCHMARK_ROOT.rglob("*")):
            if not path.is_file():
                continue
            self.assertNotEqual(path.suffix, ".pyc", f"Unexpected .pyc file: {path}")
            self.assertNotIn("__pycache__", path.parts, f"Unexpected __pycache__: {path}")
            text = path.read_text(encoding="utf-8")
            for pattern in SECRET_PATTERNS:
                self.assertIsNone(
                    pattern.search(text),
                    f"Forbidden pattern {pattern.pattern} matched in {path.relative_to(REPO_ROOT)}",
                )


if __name__ == "__main__":
    unittest.main()
