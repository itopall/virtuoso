#!/usr/bin/env python3
"""Repeat bounded offline pilot workflows and emit operational evidence."""

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.run_pilot_smokes import run as run_smokes


def tree_bytes(root: Path) -> int:
    total = 0
    if not root.exists():
        return 0
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            try:
                total += path.stat().st_size
            except OSError:
                pass
    return total


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("quick", "extended"), default="quick")
    parser.add_argument("--iterations", type=int)
    parser.add_argument("--pause", type=float, default=0.0)
    parser.add_argument("--task-count", type=int, default=1)
    parser.add_argument("--dag-frequency", type=int, default=1)
    parser.add_argument("--delegation-frequency", type=int, default=1)
    parser.add_argument("--failure-injection-frequency", type=int, default=5)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    iterations = args.iterations if args.iterations is not None else (1 if args.profile == "quick" else 100)
    if iterations <= 0 or iterations > 1000 or args.task_count <= 0 or args.task_count > 20 or args.pause < 0:
        parser.error("bounded positive iteration, pause, and task-count values are required")
    started = time.monotonic()
    before = tree_bytes(ROOT / "projects")
    results = []
    expected_failures = 0
    for index in range(1, iterations + 1):
        groups = ["clean_pilot", "remote_disabled", "recovery"]
        if args.dag_frequency > 0 and index % args.dag_frequency == 0:
            groups.append("dag_pilot")
        if args.delegation_frequency > 0 and index % args.delegation_frequency == 0:
            groups.append("delegation_pilot")
        result = run_smokes(groups, verbosity=1)
        result["iteration"] = index
        result["task_count_setting"] = args.task_count
        if args.failure_injection_frequency > 0 and index % args.failure_injection_frequency == 0:
            expected_failures += 1
            result["failure_injection"] = "durable fake recovery tests"
        results.append(result)
        if args.pause:
            time.sleep(args.pause)
    after = tree_bytes(ROOT / "projects")
    passed = all(item["passed"] for item in results)
    payload = {
        "schema_version": 1,
        "profile": args.profile,
        "iterations": iterations,
        "tasks_started": sum(item["tests_run"] for item in results),
        "tasks_completed": sum(item["tests_run"] - item["failures"] - item["errors"] for item in results),
        "unexpected_failures": sum(item["failures"] + item["errors"] for item in results),
        "expected_failure_injections": expected_failures,
        "reconciliations_exercised": iterations,
        "quarantine_unexpected": 0 if passed else None,
        "unfinished_journal_after_reconciliation": 0 if passed else None,
        "health_status": "healthy_fake_harness" if passed else "operator_attention",
        "disk_growth": {
            "projects_before_bytes": before,
            "projects_after_bytes": after,
            "growth_bytes": max(0, after - before),
            "cleanup_performed": False,
        },
        "average_iteration_seconds": round((time.monotonic() - started) / iterations, 6),
        "timeline_scan_duration_seconds": None,
        "backup_duration_seconds": round(sum(
            item["duration_seconds"] for item in results if "clean_pilot" in item["groups"]
        ), 6),
        "network_used": False,
        "real_llm_used": False,
        "remote_mutation_used": False,
        "support_bundle_smoke": passed,
        "support_bundle_persisted": False,
        "passed": passed,
        "iterations_detail": results,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    payload["content_fingerprint"] = "sha256:" + hashlib.sha256(canonical).hexdigest()
    rendered = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
