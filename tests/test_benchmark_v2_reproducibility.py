"""Verification tests for V2 benchmark reproducibility fixtures, verifier, security, and fail-closed drivers."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent
BENCHMARK_ROOT = REPO_ROOT / "benchmarks" / "virtuoso-vs-ordewell"
MANIFEST_PATH = BENCHMARK_ROOT / "manifest.json"
PROVENANCE_PATH = BENCHMARK_ROOT / "specifications" / "provenance.json"
STARTER_DIR = BENCHMARK_ROOT / "starter" / "stock-reserve-service"
VERIFIER_DIR = BENCHMARK_ROOT / "verifier"
VERIFIER_PATH = VERIFIER_DIR / "verify_benchmark.py"
DRIVERS_DIR = BENCHMARK_ROOT / "drivers"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "benchmark-fixtures.yml"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(DRIVERS_DIR))
sys.path.insert(0, str(VERIFIER_DIR))

import allowlist_proxy  # noqa: E402
import metrics_collector  # noqa: E402
import ordewell_driver  # noqa: E402
import preflight_security_check  # noqa: E402
import self_test_reference  # noqa: E402
import verify_benchmark  # noqa: E402
import virtuoso_driver  # noqa: E402

from virtuoso.agents.claude import ClaudeCodeAdapter  # noqa: E402
from virtuoso.agents.codex import CodexAdapter  # noqa: E402
from virtuoso.core.artifacts import ExecutionContextDelivery  # noqa: E402
from virtuoso.core.models import WorkspaceAccessPolicy  # noqa: E402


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


def _create_reference_workspace(root: Path) -> Path:
    ws = root / "ref-ws"
    shutil.copytree(STARTER_DIR, ws, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (ws / "stock_reserve" / "models.py").write_text(self_test_reference.REFERENCE_MODELS_PY, encoding="utf-8")
    (ws / "stock_reserve" / "server.py").write_text(self_test_reference.REFERENCE_SERVER_PY, encoding="utf-8")
    (ws / "tests" / "test_starter.py").write_text(self_test_reference.REFERENCE_TESTS_PY, encoding="utf-8")
    (ws / "tests" / "test_models.py").write_text(self_test_reference.REFERENCE_TEST_MODELS_PY, encoding="utf-8")
    (ws / "tests" / "test_http_api.py").write_text(self_test_reference.REFERENCE_TEST_HTTP_API_PY, encoding="utf-8")
    (ws / "tests" / "test_integration_e2e.py").write_text(
        self_test_reference.REFERENCE_TEST_INTEGRATION_E2E_PY, encoding="utf-8"
    )
    (ws / "README.md").write_text(self_test_reference.REFERENCE_README_MD, encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=str(ws), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(ws), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=str(ws), capture_output=True, check=True)
    subprocess.run(["git", "add", "."], cwd=str(ws), capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "Reference baseline"], cwd=str(ws), capture_output=True, check=True)
    return ws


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

        # Task 2 prompt explicitly resolves starter 501 stub contradiction
        t2_text = (BENCHMARK_ROOT / v2["prompts"]["task2"]["path"]).read_text(encoding="utf-8")
        self.assertIn("test_unimplemented_reservation_endpoint_returns_501", t2_text)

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

    def test_verifier_negative_mutations_catch_false_positives(self) -> None:
        """MEDIUM-5 regression: targeted mutations MUST fail verify_benchmark."""
        with tempfile.TemporaryDirectory(prefix="verifier-mutation-") as tmp:
            tmp_path = Path(tmp)

            # Baseline reference passes 26/26
            base_ws = _create_reference_workspace(tmp_path / "base")
            base_rep = verify_benchmark.verify_workspace(base_ws, "all")
            self.assertEqual(base_rep["exit_code"], 0, base_rep)
            self.assertEqual(base_rep["summary"]["passed"], 26)

            # Mutation 1 (t1_06): now > expires_at instead of >= fails boundary check
            m1_ws = _create_reference_workspace(tmp_path / "m1")
            models_p = m1_ws / "stock_reserve" / "models.py"
            models_p.write_text(
                models_p.read_text(encoding="utf-8").replace("now >= res.expires_at", "now > res.expires_at"),
                encoding="utf-8",
            )
            r1 = verify_benchmark.verify_workspace(m1_ws, "task1")
            self.assertEqual(r1["exit_code"], 1)
            c_t1_06 = next(c for c in r1["checks"] if c["id"] == "t1_06_ttl_expiration_and_inspection_reclaim")
            self.assertEqual(c_t1_06["status"], "FAIL")

            # Mutation 2 (t2_01): allow unknown query param on /health -> FAIL
            m2_ws = _create_reference_workspace(tmp_path / "m2")
            srv_p = m2_ws / "stock_reserve" / "server.py"
            srv_p.write_text(
                srv_p.read_text(encoding="utf-8").replace(
                    'if parsed.path == "/health":\n            if query:\n                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Unknown query parameter"})\n                return',
                    'if parsed.path == "/health":\n            if False and query:\n                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Unknown query parameter"})\n                return',
                ),
                encoding="utf-8",
            )
            r2 = verify_benchmark.verify_workspace(m2_ws, "task2")
            self.assertEqual(r2["exit_code"], 1)
            c_t2_01 = next(c for c in r2["checks"] if c["id"] == "t2_01_health_endpoint")
            self.assertEqual(c_t2_01["status"], "FAIL")

            # Mutation 3 (t3_04): zero tests / missing test_integration_e2e.py -> FAIL
            m3_ws = _create_reference_workspace(tmp_path / "m3")
            (m3_ws / "tests" / "test_integration_e2e.py").unlink()
            subprocess.run(["git", "add", "-A"], cwd=str(m3_ws), capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "drop e2e"], cwd=str(m3_ws), capture_output=True, check=True)
            r3 = verify_benchmark.verify_workspace(m3_ws, "task3")
            self.assertEqual(r3["exit_code"], 1)
            c_t3_04 = next(c for c in r3["checks"] if c["id"] == "t3_04_workspace_tests_pass")
            self.assertEqual(c_t3_04["status"], "FAIL")

            # Mutation 4 (t3_04): 0 tests discovered even when files exist -> FAIL
            m4_ws = _create_reference_workspace(tmp_path / "m4")
            for tf in (m4_ws / "tests").glob("test_*.py"):
                tf.write_text("# empty test file\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(m4_ws), capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "empty tests"], cwd=str(m4_ws), capture_output=True, check=True)
            r4 = verify_benchmark.verify_workspace(m4_ws, "task3")
            self.assertEqual(r4["exit_code"], 1)
            c_t3_04_empty = next(c for c in r4["checks"] if c["id"] == "t3_04_workspace_tests_pass")
            self.assertEqual(c_t3_04_empty["status"], "FAIL")

            # Mutation 5 (t3_05): missing .git -> FAIL
            m5_ws = _create_reference_workspace(tmp_path / "m5")
            shutil.rmtree(m5_ws / ".git")
            r5 = verify_benchmark.verify_workspace(m5_ws, "task3")
            self.assertEqual(r5["exit_code"], 1)
            c_t3_05 = next(c for c in r5["checks"] if c["id"] == "t3_05_git_hygiene_clean")
            self.assertEqual(c_t3_05["status"], "FAIL")

            # Mutation 6 (t3_03): incomplete README -> FAIL
            m6_ws = _create_reference_workspace(tmp_path / "m6")
            (m6_ws / "README.md").write_text("/health /stock/init /reservations /commit 400 404 409 unknown\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(m6_ws), capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "short readme"], cwd=str(m6_ws), capture_output=True, check=True)
            r6 = verify_benchmark.verify_workspace(m6_ws, "task3")
            self.assertEqual(r6["exit_code"], 1)
            c_t3_03 = next(c for c in r6["checks"] if c["id"] == "t3_03_readme_contract_documentation")
            self.assertEqual(c_t3_03["status"], "FAIL")

    def test_allowlist_proxy_self_test_and_pipelined_tls_bytes(self) -> None:
        """HIGH-4 regression: pipelined CONNECT + TLS ClientHello bytes in single write."""
        res = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "allowlist_proxy.py"), "--self-test"],
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["overall_status"], "PASS")
        self.assertIn("pipelined_connect_plus_tls_bytes", payload["checks"])
        self.assertIn("loopback_tcp_to_unix_bridge", payload["checks"])

    def test_drivers_fail_closed_preflight_and_blocked_live_runners(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY",
                "VIRTUOSO_BENCHMARK_AUTH_FILE",
                "VIRTUOSO_BENCHMARK_CLAUDE_AUTH_FILE",
                "VIRTUOSO_BENCHMARK_EGRESS_SOCK",
                "ORDEWELL_BENCHMARK_AUTH_FILE",
                "ORDEWELL_BENCHMARK_EGRESS_SOCK",
            }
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
        check_map = {c["id"]: c for c in v_payload["checks"]}
        self.assertIn("claude_cli", check_map)
        self.assertEqual(check_map["anthropic_auth_env"]["status"], "BLOCKED")
        self.assertEqual(check_map["egress_wiring"]["status"], "BLOCKED")
        self.assertIn("BLOCKED_EGRESS_NOT_WIRED", check_map["egress_wiring"]["detail"])

        # Virtuoso --plan-spec Gate 5 includes full canonical plan integration + publish sequence
        ps_res = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "virtuoso_driver.py"), "--plan-spec"],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        self.assertEqual(ps_res.returncode, 0)
        ps_data = json.loads(ps_res.stdout)
        self.assertEqual(
            ps_data["plan_publish_sequence"],
            [
                "create_plan_integration",
                "validate_plan_integration",
                "create_plan_publish_proposal",
                "preflight_plan_publish",
                "publish_plan",
            ],
        )

        # Virtuoso --run fails closed without --confirm-live and blocks live execution when preflight is not READY
        vr_res = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "virtuoso_driver.py"), "--run"],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        self.assertEqual(vr_res.returncode, 1)
        self.assertEqual(json.loads(vr_res.stdout)["overall_status"], "BLOCKED_LIVE_CONFIRMATION_REQUIRED")

        vr_conf_res = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "virtuoso_driver.py"), "--run", "--confirm-live"],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        self.assertEqual(vr_conf_res.returncode, 1)
        self.assertEqual(json.loads(vr_conf_res.stdout)["overall_status"], "BLOCKED")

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

        # Ordewell preflight never claims a verified gate: the daemon-side hook is BLOCKED_UNSAFE_AUTOPROGRESSION;
        # --run fails closed with BLOCKED_LIVE_CONFIRMATION_REQUIRED / BLOCKED / BLOCKED_UNSAFE_AUTOPROGRESSION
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
        o_checks = {c["id"]: c for c in o_payload["checks"]}
        self.assertIn("BLOCKED_EGRESS_NOT_WIRED", o_checks["egress_wiring"]["detail"])
        self.assertEqual(o_checks["ordewell_orchestrator_hook"]["status"], "BLOCKED")
        self.assertIn("BLOCKED_UNSAFE_AUTOPROGRESSION", o_checks["ordewell_orchestrator_hook"]["detail"])
        self.assertNotIn("ORDEWELL_GATE_VERIFIED", o_res.stdout)

        or_res = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "ordewell_driver.py"), "--run"],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        self.assertEqual(or_res.returncode, 1)
        self.assertEqual(json.loads(or_res.stdout)["overall_status"], "BLOCKED_LIVE_CONFIRMATION_REQUIRED")

        or_conf_res = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "ordewell_driver.py"), "--run", "--confirm-live"],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        self.assertEqual(or_conf_res.returncode, 1)
        self.assertEqual(json.loads(or_conf_res.stdout)["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION")

        # The default (no verified daemon-side hook) MUST preserve BLOCKED_UNSAFE_AUTOPROGRESSION,
        # and even a caller-asserted hook still fails closed on the missing live prerequisites.
        unsafe_res = ordewell_driver.execute_live_run(confirm_live=True)
        self.assertEqual(unsafe_res["exit_code"], 1)
        self.assertEqual(unsafe_res["overall_status"], "BLOCKED_UNSAFE_AUTOPROGRESSION")
        asserted_res = ordewell_driver.execute_live_run(confirm_live=True, safe_stage_hook_verified=True)
        self.assertEqual(asserted_res["exit_code"], 1)
        self.assertEqual(asserted_res["overall_status"], "BLOCKED")

    def test_ordewell_exact_version_and_stage_gate(self) -> None:
        """HIGH-3 regression: exact version token parsing & StageGateGuard."""
        self.assertTrue(ordewell_driver.is_exact_ordewell_version("0.13.1"))
        self.assertTrue(ordewell_driver.is_exact_ordewell_version("v0.13.1"))
        self.assertTrue(ordewell_driver.is_exact_ordewell_version("@ordewell/cli/0.13.1 linux-x64 node-v22.23.2"))
        self.assertFalse(ordewell_driver.is_exact_ordewell_version("0.13.10"))
        self.assertFalse(ordewell_driver.is_exact_ordewell_version("1.0.13.1"))
        self.assertFalse(ordewell_driver.is_exact_ordewell_version("0.13.1-rc1"))

        with tempfile.TemporaryDirectory(prefix="ordewell-gate-test-") as tmp:
            tmp_path = Path(tmp)
            fake_ordewell_bad = tmp_path / "ordewell-bad"
            fake_ordewell_bad.write_text("#!/bin/sh\necho '0.13.10'\n", encoding="utf-8")
            fake_ordewell_bad.chmod(0o755)
            pre_bad = ordewell_driver.run_preflight(
                ordewell_bin=str(fake_ordewell_bad),
                require_live_env=False,
            )
            bad_check = next(c for c in pre_bad["checks"] if c["id"] == "ordewell_cli_0_13_1")
            self.assertEqual(bad_check["status"], "BLOCKED")

            guard = ordewell_driver.StageGateGuard(tmp_path / "gate.json")
            ok_before, _ = guard.verify_can_enter_stage("task1")
            self.assertFalse(ok_before)
            guard.authorize_stage(stage="task1", operator_token="op-123", base_commit="abc")
            ok_t1, _ = guard.verify_can_enter_stage("task1")
            ok_t2, msg_t2 = guard.verify_can_enter_stage("task2")
            self.assertTrue(ok_t1)
            self.assertFalse(ok_t2)
            self.assertIn("BLOCKED", msg_t2)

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
            schema = json.loads((BENCHMARK_ROOT / "results" / "v2-results-schema.json").read_text(encoding="utf-8"))
            required_fields = set(schema["required_run_fields"])
            self.assertTrue(required_fields.issubset(parsed.keys()))
            self.assertTrue(required_fields.issubset(metrics_collector.REQUIRED_V2_METRIC_KEYS))

    def test_bwrap_unsupported_fails_closed_not_silent_skip(self) -> None:
        """MEDIUM-6 regression: unsupported/broken bwrap MUST return BLOCKED exit 1."""
        with tempfile.TemporaryDirectory(prefix="bwrap-missing-") as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            fake_bwrap = bin_dir / "bwrap"
            fake_bwrap.write_text(
                "#!/bin/sh\necho 'bwrap: setting up uid map: Operation not permitted' >&2\nexit 1\n",
                encoding="utf-8",
            )
            fake_bwrap.chmod(0o755)
            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}:/usr/bin:/bin"
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            res = subprocess.run(
                [sys.executable, "-B", str(DRIVERS_DIR / "preflight_security_check.py")],
                env=env,
                capture_output=True,
                text=True,
                timeout=15.0,
            )
            self.assertEqual(res.returncode, 1)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["overall_status"], "BLOCKED")

    def test_ci_workflow_checks_pr_diff_and_security(self) -> None:
        """MEDIUM-6 regression: CI workflow validates PR diff base and security checks."""
        wf = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.assertIn("fetch-depth: 0", wf)
        self.assertIn("origin/${{ github.base_ref }}...HEAD", wf)
        self.assertIn("preflight_security_check.py", wf)
        self.assertIn("allowlist_proxy.py --self-test", wf)
        self.assertIn("retention-days: 14", wf)

    def test_bwrap_security_and_canonical_dry_runs(self) -> None:
        """HIGH-1/2/3/4/MEDIUM-6 sandboxed tests (fails closed if bwrap unsupported)."""
        if not _bwrap_supported():
            sec_res = subprocess.run(
                [sys.executable, "-B", str(DRIVERS_DIR / "preflight_security_check.py")],
                capture_output=True,
                text=True,
                timeout=20.0,
            )
            self.assertEqual(sec_res.returncode, 1)
            self.fail(
                "BLOCKED: bwrap unprivileged user namespaces unavailable in this runner; "
                "failing closed instead of silently skipping sandbox security tests."
            )

        # 1. Full preflight security check (includes --clearenv, --ro-workspace, --egress-sock bridge)
        sec_res = subprocess.run(
            [sys.executable, "-B", str(DRIVERS_DIR / "preflight_security_check.py")],
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        self.assertEqual(sec_res.returncode, 0, sec_res.stderr + sec_res.stdout)
        sec_data = json.loads(sec_res.stdout)
        self.assertEqual(sec_data["overall_status"], "PASS")
        sec_ids = {c["id"] for c in sec_data["checks"]}
        self.assertIn("env_clearenv_isolation", sec_ids)
        self.assertIn("ro_workspace_probe_enforced", sec_ids)
        self.assertIn("egress_bridge_isolation", sec_ids)
        self.assertIn("workdir_traversal_rejected", sec_ids)
        self.assertIn("symlink_escape_rejected", sec_ids)

        # 2. bwrap_wrapper rejects forbidden broad --ro-dir mounts
        with tempfile.TemporaryDirectory(prefix="bwrap-ro-guard-") as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            bad_ro = subprocess.run(
                [str(DRIVERS_DIR / "bwrap_wrapper.sh"), "--workspace", str(ws), "--ro-dir", "/tmp", "--", "/bin/true"],
                capture_output=True,
                text=True,
                timeout=10.0,
            )
            self.assertNotEqual(bad_ro.returncode, 0)
            self.assertIn("BLOCKED", bad_ro.stderr)

        # 3. Virtuoso canonical dry-run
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
        self.assertTrue(v_data["dry_run_adapter_used"])
        self.assertFalse(v_data["live_cli_integration_executed"])
        self.assertEqual(v_data["live_execution_status"], "BLOCKED_LIVE_CONFIRMATION_REQUIRED")
        self.assertEqual(v_data["canonical_records"]["review_status"], "pending")
        self.assertIsNone(v_data["canonical_records"]["review_decision"])

        # 4. Ordewell dry-run explicitly marks live orchestrator as BLOCKED_NOT_INTEGRATED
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
        self.assertEqual(o_data["live_integration_status"], "BLOCKED_NOT_INTEGRATED")
        self.assertFalse(o_data["live_orchestrator_wired"])
        self.assertTrue(o_data["stage_gate_guard"]["task2_auto_start_blocked"])

    def test_sandboxed_process_runner_with_real_codex_and_claude_adapters(self) -> None:
        """HIGH-2 regression: SandboxedProcessRunner supports real CodexAdapter/ClaudeCodeAdapter detect() + execute()."""
        if not _bwrap_supported():
            self.fail("BLOCKED: bwrap required for SandboxedProcessRunner adapter test")

        with tempfile.TemporaryDirectory(prefix="virtuoso-real-adapter-") as tmp:
            root = Path(tmp).resolve()
            bin_dir = root / "mock-bin"
            bin_dir.mkdir()
            ws = root / "workspace"
            ws.mkdir()
            task_dir = ws / ".virtuoso-state" / "tasks" / "task_1"
            task_dir.mkdir(parents=True)
            task_file = task_dir / "task.md"
            task_file.write_text("# Task 1\n", encoding="utf-8")

            mock_codex = bin_dir / "mock_codex"
            mock_codex.write_text(
                f"""#!{sys.executable} -B
import os, pathlib, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.147.0")
elif args == ["--help"]:
    print("--sandbox read-only workspace-write --ask-for-approval never")
elif args == ["exec", "--help"]:
    print("Run Codex non-interactively --cd --ephemeral --ignore-user-config --color")
elif "--version" in args:
    assert os.getcwd() == "/workspace", f"Expected /workspace cwd, got {{os.getcwd()}}"
    assert "OPENAI_API_KEY" not in os.environ
    print("codex-cli 0.147.0")
else:
    cd_idx = args.index("--cd")
    assert args[cd_idx + 1] == "/workspace", f"Expected --cd /workspace, got {{args[cd_idx + 1]}}"
    assert os.getcwd() == "/workspace"
    assert "OPENAI_API_KEY" not in os.environ
    pathlib.Path("/workspace/codex_mock_output.txt").write_text("ok\\n", encoding="utf-8")
    print("MOCK_CODEX_EXEC_OK")
""",
                encoding="utf-8",
            )
            mock_codex.chmod(0o755)

            mock_claude = bin_dir / "mock_claude"
            mock_claude.write_text(
                f"""#!{sys.executable} -B
import os, pathlib, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.0 (Claude Code)")
else:
    assert os.getcwd() == "/workspace"
    assert "ANTHROPIC_API_KEY" not in os.environ
    pathlib.Path("/workspace/claude_mock_output.txt").write_text("ok\\n", encoding="utf-8")
    print("MOCK_CLAUDE_EXEC_OK")
""",
                encoding="utf-8",
            )
            mock_claude.chmod(0o755)

            runner = virtuoso_driver.SandboxedProcessRunner(
                DRIVERS_DIR / "bwrap_wrapper.sh",
                ro_dirs=[bin_dir],
            )
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{bin_dir}:{old_path}"
            os.environ["OPENAI_API_KEY"] = "sk-sentinel-host-key-do-not-leak"
            os.environ["ANTHROPIC_API_KEY"] = "sk-ant-sentinel-host-key-do-not-leak"
            try:
                codex_adapter = CodexAdapter("codex", "Codex", "mock_codex", 15.0, process_runner=runner)
                cap = codex_adapter.detect()
                self.assertTrue(cap.available, cap.reason)
                self.assertTrue(cap.supported, cap.reason)
                self.assertEqual(cap.version, "codex-cli 0.147.0")

                ctx = ExecutionContextDelivery(
                    schema_version=1,
                    context_id="ctx-1",
                    task_id="task_1",
                    attempt=1,
                    content_fingerprint="sha256:" + "a" * 64,
                    delivery_fingerprint="sha256:" + "b" * 64,
                    rendered="Implement task 1",
                )
                policy = WorkspaceAccessPolicy.for_workspace(ws, mutation_required=True)
                exec_res = codex_adapter.execute(
                    task_file,
                    ws,
                    execution_path=ws,
                    execution_context=ctx,
                    workspace_access=policy,
                )
                self.assertTrue(exec_res.success, exec_res.stderr + exec_res.stdout)
                self.assertTrue((ws / "codex_mock_output.txt").is_file())

                claude_adapter = ClaudeCodeAdapter("claude-code", "Claude", "mock_claude", 15.0, process_runner=runner)
                c_cap = claude_adapter.detect()
                self.assertTrue(c_cap.available, c_cap.reason)
                self.assertTrue(c_cap.supported, c_cap.reason)
                c_res = claude_adapter.execute(
                    task_file,
                    ws,
                    execution_path=ws,
                    execution_context=ctx,
                    workspace_access=policy,
                )
                self.assertTrue(c_res.success, c_res.stderr + c_res.stdout)
                self.assertTrue((ws / "claude_mock_output.txt").is_file())
            finally:
                os.environ["PATH"] = old_path
                os.environ.pop("OPENAI_API_KEY", None)
                os.environ.pop("ANTHROPIC_API_KEY", None)

    def test_ordewell_mock_daemon_negative_stage_transition_and_scope_violation(self) -> None:
        """HIGH-3 regression: mock daemon inside bwrap blocked on Task 2 transition & scope leak."""
        if not _bwrap_supported():
            self.fail("BLOCKED: bwrap required for Ordewell mock daemon test")

        with tempfile.TemporaryDirectory(prefix="ordewell-mock-daemon-") as tmp:
            root = Path(tmp).resolve()
            bin_dir = root / "bin"
            bin_dir.mkdir()
            ws = root / "ws"
            ws.mkdir()

            spawn_marker = root / "ordewell-cli-was-spawned"
            mock_ordewell = bin_dir / "ordewell"
            mock_ordewell.write_text(
                f"""#!{sys.executable} -B
import json, pathlib, sys
pathlib.Path({str(spawn_marker)!r}).write_text("spawned")
print(json.dumps({{"changed_files": ["stock_reserve/models.py"]}}))
""",
                encoding="utf-8",
            )
            mock_ordewell.chmod(0o755)

            guard = ordewell_driver.StageGateGuard(root / "gate.json")
            guard.authorize_stage(stage="task1", operator_token="op-token", base_commit="abc123")

            # `ordewell run --stage` does not exist in @ordewell/cli@0.13.1: the CLI stage path is
            # disabled fail-closed and must never spawn the binary, whatever the legacy flag says.
            for flag in (False, True):
                runner = ordewell_driver.OrdewellStageRunner(
                    workspace=ws,
                    guard=guard,
                    ordewell_bin=str(mock_ordewell),
                    live_orchestrator_hook_verified=flag,
                )
                for next_stage in (None, "task2"):
                    res = runner.execute_stage("task1", requested_next_stage=next_stage)
                    self.assertEqual(res["exit_code"], 1)
                    self.assertEqual(res["overall_status"], "BLOCKED_NOT_INTEGRATED")
                    self.assertFalse(res["process_spawned"])
                    self.assertEqual(res["daemon_calls"], 0)
                # An unauthorized stage is refused by the gate before anything else.
                r_t2 = runner.execute_stage("task2")
                self.assertEqual(r_t2["overall_status"], "BLOCKED")
                self.assertIn("task2", r_t2["reason"])
            self.assertFalse(spawn_marker.exists(), "disabled CLI stage path must not spawn ordewell")
            # The disabled path never consumes the operator authorization.
            self.assertTrue(guard.verify_can_enter_stage("task1")[0])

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
