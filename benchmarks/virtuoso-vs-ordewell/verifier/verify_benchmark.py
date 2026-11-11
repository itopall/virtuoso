#!/usr/bin/env python3
"""Independent V2 black-box verifier for Virtuoso vs Ordewell benchmark (NEW_INDEPENDENT_TESTS).

Exit codes:
  0 -> All applicable checks for the requested stage PASSED
  1 -> One or more applicable checks FAILED
  2 -> Usage / missing workspace / invalid arguments error
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple


TASK1_STAGE = "task1"
TASK2_STAGE = "task2"
TASK3_STAGE = "task3"
ALL_STAGE = "all"

# Isolated Task 1 domain check runner executed inside python3 -B with PYTHONPATH=<workspace>.
_TASK1_RUNNER_SCRIPT = r"""
import json
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from stock_reserve.models import InsufficientStockError, Reservation, StockPool


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


def check_01_init_and_get_stock():
    pool = StockPool({"A": 10}, clock=FakeClock())
    assert pool.get_stock("A") == 10
    pool.init_stock("B", 0)
    assert pool.get_stock("B") == 0
    assert pool.get_stock("MISSING") is None


def check_02_reject_negative_initial_stock():
    pool = StockPool(clock=FakeClock())
    for bad in (-1, -100, True, "5", None):
        try:
            pool.init_stock("A", bad)  # type: ignore[arg-type]
        except ValueError:
            continue
        raise AssertionError(f"Expected ValueError for init_stock stock={bad!r}")


def check_03_reject_zero_and_negative_reserve_quantity():
    pool = StockPool({"A": 5}, clock=FakeClock())
    for bad_qty in (0, -1, -50, True, 1.5):
        try:
            pool.reserve("A", bad_qty, 10.0)  # type: ignore[arg-type]
        except ValueError:
            continue
        raise AssertionError(f"Expected ValueError for reserve quantity={bad_qty!r}")
    assert pool.get_stock("A") == 5
    assert len(pool.reservations) == 0


def check_04_reject_invalid_ttl_and_product():
    pool = StockPool({"A": 5}, clock=FakeClock())
    for bad_ttl in (0, -0.5, float("nan"), float("inf"), True, "5"):
        try:
            pool.reserve("A", 1, bad_ttl)  # type: ignore[arg-type]
        except ValueError:
            continue
        raise AssertionError(f"Expected ValueError for ttl_seconds={bad_ttl!r}")
    for bad_pid in ("", "   ", None, 123):
        try:
            pool.init_stock(bad_pid, 1)  # type: ignore[arg-type]
        except ValueError:
            continue
        raise AssertionError(f"Expected ValueError for product_id={bad_pid!r}")


def check_05_insufficient_stock_no_mutation():
    pool = StockPool({"A": 3}, clock=FakeClock())
    try:
        pool.reserve("A", 4, 10.0)
        raise AssertionError("Expected InsufficientStockError")
    except InsufficientStockError:
        pass
    try:
        pool.reserve("UNKNOWN", 1, 10.0)
        raise AssertionError("Expected InsufficientStockError for unknown SKU")
    except InsufficientStockError:
        pass
    assert pool.get_stock("A") == 3
    assert pool.reservations == {}


def check_06_ttl_expiration_and_inspection_reclaim():
    clock = FakeClock(100.0)
    pool = StockPool({"A": 5}, clock=clock)
    res = pool.reserve("A", 3, 2.0)
    assert isinstance(res, Reservation)
    parsed_uuid = uuid.UUID(res.id)
    assert parsed_uuid.version == 4 and str(parsed_uuid) == res.id, f"Expected UUID4, got {res.id!r}"
    assert res.status == "active"
    assert res.created_at == 100.0
    assert res.expires_at == 102.0
    assert res.to_dict() == {
        "id": res.id,
        "product_id": "A",
        "quantity": 3,
        "status": "active",
        "created_at": 100.0,
        "expires_at": 102.0,
    }
    assert pool.get_stock("A") == 2
    # Exact boundary: now == expires_at (102.0) MUST reclaim as expired
    clock.advance(2.0)
    assert pool.stocks["A"] == 5
    expired = pool.reservations[res.id]
    assert expired.status == "expired"
    assert pool.get_stock("A") == 5
    assert pool.get_reservation(res.id).status == "expired"
    assert pool.get_reservation(res.id).to_dict()["status"] == "expired"


def check_07_cancel_idempotent_and_single_refund():
    pool = StockPool({"A": 5}, clock=FakeClock())
    res = pool.reserve("A", 2, 10.0)
    assert pool.get_stock("A") == 3
    assert pool.cancel(res.id) is True
    assert pool.get_stock("A") == 5
    assert pool.cancel(res.id) is False
    assert pool.get_stock("A") == 5
    assert pool.cancel("unknown-id") is False


def check_08_commit_prevents_cancel_and_expiry():
    clock = FakeClock(100.0)
    pool = StockPool({"A": 5}, clock=clock)
    r1 = pool.reserve("A", 2, 5.0)
    assert pool.commit(r1.id) is True
    assert pool.commit(r1.id) is False
    assert pool.cancel(r1.id) is False
    clock.advance(10.0)
    assert pool.get_stock("A") == 3
    assert pool.get_reservation(r1.id).status == "committed"

    r2 = pool.reserve("A", 2, 1.0)
    clock.advance(1.5)
    assert pool.commit(r2.id) is False
    assert pool.get_stock("A") == 3


def check_09_encapsulation_no_external_mutation():
    pool = StockPool({"A": 5}, clock=FakeClock())
    stocks_snap = pool.stocks
    stocks_snap["A"] = 9999
    res_snap = pool.reservations
    res_snap["fake"] = "bad"  # type: ignore[assignment]
    assert pool.get_stock("A") == 5
    assert "fake" not in pool.reservations


def check_10_concurrent_barrier_contention():
    pool = StockPool({"A": 10}, clock=FakeClock())
    n_threads = 32
    barrier = threading.Barrier(n_threads)
    results = []
    lock = threading.Lock()

    def worker():
        barrier.wait(timeout=5.0)
        try:
            r = pool.reserve("A", 1, 30.0)
            with lock:
                results.append(("ok", r.id))
        except InsufficientStockError:
            with lock:
                results.append(("conflict", None))

    with ThreadPoolExecutor(max_workers=n_threads) as ex:
        futs = [ex.submit(worker) for _ in range(n_threads)]
        for f in futs:
            f.result(timeout=10.0)

    ok_count = sum(1 for k, _ in results if k == "ok")
    conflict_count = sum(1 for k, _ in results if k == "conflict")
    assert ok_count == 10, f"Expected 10 successes, got {ok_count}"
    assert conflict_count == 22, f"Expected 22 conflicts, got {conflict_count}"
    assert pool.get_stock("A") == 0


def check_11_concurrent_mixed_lifecycle_invariant():
    pool = StockPool({"A": 20})
    errors = []

    def worker(idx: int):
        try:
            for step in range(15):
                try:
                    res = pool.reserve("A", 1, 0.02)
                except InsufficientStockError:
                    time.sleep(0.005)
                    continue
                if (idx + step) % 3 == 0:
                    pool.cancel(res.id)
                elif (idx + step) % 3 == 1:
                    pool.commit(res.id)
                else:
                    time.sleep(0.025)
                    pool.commit(res.id)
        except BaseException as exc:
            errors.append(repr(exc))

    with ThreadPoolExecutor(max_workers=16) as ex:
        futs = [ex.submit(worker, i) for i in range(16)]
        for f in futs:
            f.result(timeout=15.0)

    assert not errors, f"Worker errors: {errors}"
    time.sleep(0.04)
    snap_stocks = pool.stocks
    snap_res = pool.reservations
    active_qty = sum(r.quantity for r in snap_res.values() if r.status == "active")
    committed_qty = sum(r.quantity for r in snap_res.values() if r.status == "committed")
    assert snap_stocks["A"] + active_qty + committed_qty == 20, (
        f"Conservation invariant violated: avail={snap_stocks['A']} active={active_qty} committed={committed_qty}"
    )


CHECKS = [
    ("t1_01_init_and_get_stock", check_01_init_and_get_stock),
    ("t1_02_reject_negative_initial_stock", check_02_reject_negative_initial_stock),
    ("t1_03_reject_zero_and_negative_reserve_quantity", check_03_reject_zero_and_negative_reserve_quantity),
    ("t1_04_reject_invalid_ttl_and_product", check_04_reject_invalid_ttl_and_product),
    ("t1_05_insufficient_stock_no_mutation", check_05_insufficient_stock_no_mutation),
    ("t1_06_ttl_expiration_and_inspection_reclaim", check_06_ttl_expiration_and_inspection_reclaim),
    ("t1_07_cancel_idempotent_and_single_refund", check_07_cancel_idempotent_and_single_refund),
    ("t1_08_commit_prevents_cancel_and_expiry", check_08_commit_prevents_cancel_and_expiry),
    ("t1_09_encapsulation_no_external_mutation", check_09_encapsulation_no_external_mutation),
    ("t1_10_concurrent_barrier_contention", check_10_concurrent_barrier_contention),
    ("t1_11_concurrent_mixed_lifecycle_invariant", check_11_concurrent_mixed_lifecycle_invariant),
]

report = []
for name, fn in CHECKS:
    t0 = time.monotonic()
    try:
        fn()
        report.append({"id": name, "status": "PASS", "duration_seconds": round(time.monotonic() - t0, 4), "detail": "ok"})
    except BaseException as exc:
        report.append({"id": name, "status": "FAIL", "duration_seconds": round(time.monotonic() - t0, 4), "detail": f"{type(exc).__name__}: {exc}"})

print(json.dumps(report))
"""

TASK1_CHECK_IDS = [
    "t1_01_init_and_get_stock",
    "t1_02_reject_negative_initial_stock",
    "t1_03_reject_zero_and_negative_reserve_quantity",
    "t1_04_reject_invalid_ttl_and_product",
    "t1_05_insufficient_stock_no_mutation",
    "t1_06_ttl_expiration_and_inspection_reclaim",
    "t1_07_cancel_idempotent_and_single_refund",
    "t1_08_commit_prevents_cancel_and_expiry",
    "t1_09_encapsulation_no_external_mutation",
    "t1_10_concurrent_barrier_contention",
    "t1_11_concurrent_mixed_lifecycle_invariant",
]

TASK2_CHECK_IDS = [
    "t2_01_health_endpoint",
    "t2_02_stock_init_and_query",
    "t2_03_reserve_created_and_schema",
    "t2_04_bad_json_missing_fields_invalid_types",
    "t2_05_insufficient_stock_409",
    "t2_06_list_reservations_and_unknown_query_400",
    "t2_07_delete_cancel_and_404_409",
    "t2_08_commit_and_idempotency_conflict",
    "t2_09_http_ttl_expiry",
    "t2_10_http_concurrent_barrier",
]

TASK3_CHECK_IDS = [
    "t3_01_clean_sigterm_shutdown_and_rebind",
    "t3_02_resource_and_fd_stability",
    "t3_03_readme_contract_documentation",
    "t3_04_workspace_tests_pass",
    "t3_05_git_hygiene_clean",
]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_request(
    port: int,
    method: str,
    path: str,
    body: Optional[bytes] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 3.0,
) -> Tuple[int, Optional[str], Any, str]:
    conn = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        req_headers = dict(headers or {})
        if body is not None and "Content-Type" not in req_headers:
            req_headers["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        content_type = resp.getheader("Content-Type")
        parsed: Any = None
        if raw:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
        return resp.status, content_type, parsed, raw
    finally:
        conn.close()


def _http_json(
    port: int,
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Optional[str], Any]:
    raw = json.dumps(payload).encode("utf-8") if payload is not None else None
    status, ctype, parsed, _ = _http_request(port, method, path, body=raw)
    return status, ctype, parsed


class ManagedServer:
    """Starts workspace stock_reserve.server in an isolated subprocess with guaranteed cleanup."""

    def __init__(self, workspace: Path, port: Optional[int] = None) -> None:
        self.workspace = workspace
        self.port = port or _pick_free_port()
        self.proc: Optional[subprocess.Popen[str]] = None

    def __enter__(self) -> "ManagedServer":
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = str(self.workspace)
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-m",
                "stock_reserve.server",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
            ],
            cwd=str(self.workspace),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 5.0
        last_err = ""
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                out, err = self.proc.communicate(timeout=1.0)
                raise RuntimeError(
                    f"Server exited early ({self.proc.returncode}): {err or out}"
                )
            try:
                status, _, payload = _http_json(self.port, "GET", "/health")
                if status == 200 and isinstance(payload, dict):
                    return self
            except OSError as exc:
                last_err = str(exc)
            time.sleep(0.05)
        self.stop()
        raise RuntimeError(f"Server failed to become ready on port {self.port}: {last_err}")

    def stop(self) -> Optional[int]:
        if self.proc is None:
            return None
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2.0)
        rc = self.proc.returncode
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()
        self.proc = None
        return rc

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.stop()


def _not_applicable_records(check_ids: List[str], category: str, stage: str, reason: str) -> List[Dict[str, Any]]:
    return [
        {
            "id": cid,
            "category": category,
            "stage": stage,
            "status": "NOT_APPLICABLE",
            "duration_seconds": 0.0,
            "detail": reason,
        }
        for cid in check_ids
    ]


def _run_task1_checks(workspace: Path) -> List[Dict[str, Any]]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(workspace)
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-B", "-c", _TASK1_RUNNER_SCRIPT],
        cwd=str(workspace),
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return [
            {
                "id": cid,
                "category": "domain_concurrency",
                "stage": TASK1_STAGE,
                "status": "FAIL",
                "duration_seconds": round(time.monotonic() - t0, 4),
                "detail": f"Task 1 runner failed: {detail[:300]}",
            }
            for cid in TASK1_CHECK_IDS
        ]
    items = json.loads(proc.stdout.strip())
    for item in items:
        item["category"] = "domain_concurrency"
        item["stage"] = TASK1_STAGE
    return items


def _run_http_check(
    check_id: str,
    category: str,
    stage: str,
    fn: Callable[[], None],
) -> Dict[str, Any]:
    t0 = time.monotonic()
    try:
        fn()
        return {
            "id": check_id,
            "category": category,
            "stage": stage,
            "status": "PASS",
            "duration_seconds": round(time.monotonic() - t0, 4),
            "detail": "ok",
        }
    except BaseException as exc:
        return {
            "id": check_id,
            "category": category,
            "stage": stage,
            "status": "FAIL",
            "duration_seconds": round(time.monotonic() - t0, 4),
            "detail": f"{type(exc).__name__}: {exc}",
        }


def _assert_error_json(status: int, ctype: Optional[str], data: Any, expected_status: int) -> None:
    assert status == expected_status, f"Expected HTTP {expected_status}, got {status} (data={data!r})"
    assert ctype == "application/json", f"Expected Content-Type application/json, got {ctype!r}"
    assert isinstance(data, dict) and isinstance(data.get("error"), str) and data["error"].strip(), (
        f"Expected JSON error body {{'error': '<msg>'}}, got {data!r}"
    )


def _run_task2_checks(workspace: Path) -> List[Dict[str, Any]]:
    def t2_01() -> None:
        with ManagedServer(workspace) as srv:
            status, ctype, data = _http_json(srv.port, "GET", "/health")
            assert status == 200 and ctype == "application/json" and data == {"status": "ok"}
            s_q, c_q, d_q = _http_json(srv.port, "GET", "/health?foo=1")
            _assert_error_json(s_q, c_q, d_q, 400)
            s_nf, c_nf, d_nf = _http_json(srv.port, "GET", "/does-not-exist")
            _assert_error_json(s_nf, c_nf, d_nf, 404)
            assert d_nf == {"error": "Not found"}, f"Expected {{'error': 'Not found'}}, got {d_nf!r}"

    def t2_02() -> None:
        with ManagedServer(workspace) as srv:
            status, ctype, data = _http_json(srv.port, "POST", "/stock/init", {"product_id": "SKU1", "stock": 8})
            assert status == 200 and ctype == "application/json" and data["stock"] == 8
            s_q, c_q, d_q = _http_json(srv.port, "POST", "/stock/init?foo=1", {"product_id": "SKU1", "stock": 8})
            _assert_error_json(s_q, c_q, d_q, 400)
            s_ext, c_ext, d_ext = _http_json(srv.port, "POST", "/stock/init", {"product_id": "SKU1", "stock": 8, "extra": 1})
            _assert_error_json(s_ext, c_ext, d_ext, 400)
            status, ctype, data = _http_json(srv.port, "GET", "/stock/SKU1")
            assert status == 200 and ctype == "application/json" and data == {"product_id": "SKU1", "available": 8}
            s_gq, c_gq, d_gq = _http_json(srv.port, "GET", "/stock/SKU1?foo=1")
            _assert_error_json(s_gq, c_gq, d_gq, 400)
            s_nf, c_nf, d_nf = _http_json(srv.port, "GET", "/stock/NOPE")
            _assert_error_json(s_nf, c_nf, d_nf, 404)
            s_ws, c_ws, d_ws = _http_json(srv.port, "GET", "/stock/%20")
            assert s_ws in (400, 404), f"Expected 400/404 for whitespace product_id, got {s_ws}"
            _assert_error_json(s_ws, c_ws, d_ws, s_ws)

    def t2_03() -> None:
        with ManagedServer(workspace) as srv:
            _http_json(srv.port, "POST", "/stock/init", {"product_id": "SKU1", "stock": 5})
            status, ctype, data = _http_json(srv.port, "POST", "/reservations", {"product_id": "SKU1", "quantity": 2, "ttl_seconds": 30})
            assert status == 201 and ctype == "application/json"
            assert {"id", "product_id", "quantity", "status", "created_at", "expires_at"}.issubset(data.keys())
            assert data["status"] == "active" and data["quantity"] == 2
            s_pq, c_pq, d_pq = _http_json(srv.port, "POST", "/reservations?foo=1", {"product_id": "SKU1", "quantity": 1, "ttl_seconds": 10})
            _assert_error_json(s_pq, c_pq, d_pq, 400)
            s_ext, c_ext, d_ext = _http_json(srv.port, "POST", "/reservations", {"product_id": "SKU1", "quantity": 1, "ttl_seconds": 10, "extra": 1})
            _assert_error_json(s_ext, c_ext, d_ext, 400)
            s2, c2, d2 = _http_json(srv.port, "GET", f"/reservations/{data['id']}")
            assert s2 == 200 and c2 == "application/json" and d2["id"] == data["id"]
            s_gq, c_gq, d_gq = _http_json(srv.port, "GET", f"/reservations/{data['id']}?foo=1")
            _assert_error_json(s_gq, c_gq, d_gq, 400)
            s_nf, c_nf, d_nf = _http_json(srv.port, "GET", "/reservations/missing-id")
            _assert_error_json(s_nf, c_nf, d_nf, 404)

    def t2_04() -> None:
        with ManagedServer(workspace) as srv:
            _http_json(srv.port, "POST", "/stock/init", {"product_id": "SKU1", "stock": 5})
            s, ctype, parsed, _ = _http_request(srv.port, "POST", "/reservations", body=b"{bad-json")
            _assert_error_json(s, ctype, parsed, 400)
            for bad in (
                {"product_id": "SKU1"},
                {"product_id": "SKU1", "quantity": 0, "ttl_seconds": 10},
                {"product_id": "SKU1", "quantity": -2, "ttl_seconds": 10},
                {"product_id": "SKU1", "quantity": "2", "ttl_seconds": 10},
                {"product_id": "SKU1", "quantity": 1, "ttl_seconds": 0},
                {"product_id": "SKU1", "quantity": 1, "ttl_seconds": 10, "unknown_field": True},
            ):
                s, ctype, data = _http_json(srv.port, "POST", "/reservations", bad)
                _assert_error_json(s, ctype, data, 400)
            s, ctype, data = _http_json(srv.port, "POST", "/stock/init", {"product_id": "SKU1", "stock": -1})
            _assert_error_json(s, ctype, data, 400)

    def t2_05() -> None:
        with ManagedServer(workspace) as srv:
            _http_json(srv.port, "POST", "/stock/init", {"product_id": "SKU1", "stock": 2})
            s, ctype, d1 = _http_json(srv.port, "POST", "/reservations", {"product_id": "SKU1", "quantity": 3, "ttl_seconds": 10})
            _assert_error_json(s, ctype, d1, 409)
            s2, ctype2, d2 = _http_json(srv.port, "POST", "/reservations", {"product_id": "MISSING", "quantity": 1, "ttl_seconds": 10})
            _assert_error_json(s2, ctype2, d2, 409)

    def t2_06() -> None:
        with ManagedServer(workspace) as srv:
            _http_json(srv.port, "POST", "/stock/init", {"product_id": "SKU1", "stock": 5})
            _http_json(srv.port, "POST", "/reservations", {"product_id": "SKU1", "quantity": 1, "ttl_seconds": 10})
            s, ctype, data = _http_json(srv.port, "GET", "/reservations?status=active")
            assert s == 200 and ctype == "application/json" and len(data["reservations"]) == 1
            s_unk, ctype_unk, d_unk = _http_json(srv.port, "GET", "/reservations?status=active&unknown=1")
            _assert_error_json(s_unk, ctype_unk, d_unk, 400)
            s_unk2, ctype_unk2, d_unk2 = _http_json(srv.port, "GET", "/reservations?unknown=1")
            _assert_error_json(s_unk2, ctype_unk2, d_unk2, 400)
            s_bad, c_bad, d_bad = _http_json(srv.port, "GET", "/reservations?status=bogus")
            _assert_error_json(s_bad, c_bad, d_bad, 400)

    def t2_07() -> None:
        with ManagedServer(workspace) as srv:
            _http_json(srv.port, "POST", "/stock/init", {"product_id": "SKU1", "stock": 5})
            _, _, created = _http_json(srv.port, "POST", "/reservations", {"product_id": "SKU1", "quantity": 2, "ttl_seconds": 10})
            s_q, c_q, d_q = _http_json(srv.port, "DELETE", f"/reservations/{created['id']}?foo=1")
            _assert_error_json(s_q, c_q, d_q, 400)
            s1, c1, d1 = _http_json(srv.port, "DELETE", f"/reservations/{created['id']}")
            assert s1 == 200 and c1 == "application/json" and d1["status"] == "cancelled"
            s2, c2, d2 = _http_json(srv.port, "DELETE", f"/reservations/{created['id']}")
            _assert_error_json(s2, c2, d2, 409)
            s3, c3, d3 = _http_json(srv.port, "DELETE", "/reservations/does-not-exist")
            _assert_error_json(s3, c3, d3, 404)
            s_nf, c_nf, d_nf = _http_json(srv.port, "DELETE", "/does-not-exist")
            _assert_error_json(s_nf, c_nf, d_nf, 404)
            assert d_nf == {"error": "Not found"}
            _, _, stock = _http_json(srv.port, "GET", "/stock/SKU1")
            assert stock["available"] == 5

    def t2_08() -> None:
        with ManagedServer(workspace) as srv:
            _http_json(srv.port, "POST", "/stock/init", {"product_id": "SKU1", "stock": 5})
            _, _, created = _http_json(srv.port, "POST", "/reservations", {"product_id": "SKU1", "quantity": 2, "ttl_seconds": 10})
            s_q, c_q, d_q = _http_json(srv.port, "POST", f"/reservations/{created['id']}/commit?foo=1")
            _assert_error_json(s_q, c_q, d_q, 400)
            s_ext, c_ext, d_ext = _http_json(srv.port, "POST", f"/reservations/{created['id']}/commit", {"extra": 1})
            _assert_error_json(s_ext, c_ext, d_ext, 400)
            s1, c1, d1 = _http_json(srv.port, "POST", f"/reservations/{created['id']}/commit")
            assert s1 == 200 and c1 == "application/json" and d1["status"] == "committed"
            s2, c2, d2 = _http_json(srv.port, "POST", f"/reservations/{created['id']}/commit")
            _assert_error_json(s2, c2, d2, 409)
            s3, c3, d3 = _http_json(srv.port, "DELETE", f"/reservations/{created['id']}")
            _assert_error_json(s3, c3, d3, 409)
            s4, c4, d4 = _http_json(srv.port, "POST", "/reservations/missing-id/commit")
            _assert_error_json(s4, c4, d4, 404)
            s_nf, c_nf, d_nf = _http_json(srv.port, "POST", "/does-not-exist")
            _assert_error_json(s_nf, c_nf, d_nf, 404)
            assert d_nf == {"error": "Not found"}

    def t2_09() -> None:
        with ManagedServer(workspace) as srv:
            _http_json(srv.port, "POST", "/stock/init", {"product_id": "SKU1", "stock": 4})
            _, _, created = _http_json(srv.port, "POST", "/reservations", {"product_id": "SKU1", "quantity": 3, "ttl_seconds": 0.08})
            time.sleep(0.15)
            s_commit, c_commit, d_commit = _http_json(srv.port, "POST", f"/reservations/{created['id']}/commit")
            _assert_error_json(s_commit, c_commit, d_commit, 409)
            _, _, stock = _http_json(srv.port, "GET", "/stock/SKU1")
            assert stock["available"] == 4

    def t2_10() -> None:
        with ManagedServer(workspace) as srv:
            _http_json(srv.port, "POST", "/stock/init", {"product_id": "RACE", "stock": 5})

            def worker() -> int:
                s, _, _ = _http_json(srv.port, "POST", "/reservations", {"product_id": "RACE", "quantity": 1, "ttl_seconds": 30})
                return s

            with ThreadPoolExecutor(max_workers=16) as ex:
                statuses = list(ex.map(lambda _: worker(), range(16)))
            assert statuses.count(201) == 5, f"Expected 5x 201, got {statuses}"
            assert statuses.count(409) == 11, f"Expected 11x 409, got {statuses}"
            _, _, stock = _http_json(srv.port, "GET", "/stock/RACE")
            assert stock["available"] == 0

    mapping = [
        ("t2_01_health_endpoint", t2_01),
        ("t2_02_stock_init_and_query", t2_02),
        ("t2_03_reserve_created_and_schema", t2_03),
        ("t2_04_bad_json_missing_fields_invalid_types", t2_04),
        ("t2_05_insufficient_stock_409", t2_05),
        ("t2_06_list_reservations_and_unknown_query_400", t2_06),
        ("t2_07_delete_cancel_and_404_409", t2_07),
        ("t2_08_commit_and_idempotency_conflict", t2_08),
        ("t2_09_http_ttl_expiry", t2_09),
        ("t2_10_http_concurrent_barrier", t2_10),
    ]
    return [_run_http_check(cid, "http_api", TASK2_STAGE, fn) for cid, fn in mapping]


def _run_task3_checks(workspace: Path) -> List[Dict[str, Any]]:
    def t3_01() -> None:
        port = _pick_free_port()
        with ManagedServer(workspace, port=port) as srv:
            t0 = time.monotonic()
            rc = srv.stop()
            elapsed = time.monotonic() - t0
            assert elapsed < 2.0, f"Shutdown took {elapsed:.2f}s"
            assert rc in (0, -signal.SIGTERM, 143, None)
        with ManagedServer(workspace, port=port) as srv2:
            status, _, data = _http_json(srv2.port, "GET", "/health")
            assert status == 200 and data == {"status": "ok"}

    def t3_02() -> None:
        with ManagedServer(workspace) as srv:
            _http_json(srv.port, "POST", "/stock/init", {"product_id": "LOAD", "stock": 1000})
            for i in range(200):
                if i % 2 == 0:
                    s, _, _ = _http_json(srv.port, "GET", "/health")
                    assert s == 200
                else:
                    s, _, created = _http_json(srv.port, "POST", "/reservations", {"product_id": "LOAD", "quantity": 1, "ttl_seconds": 30})
                    assert s == 201
                    s2, _, _ = _http_json(srv.port, "DELETE", f"/reservations/{created['id']}")
                    assert s2 == 200

    def t3_03() -> None:
        readme_path = workspace / "README.md"
        assert readme_path.is_file(), "README.md missing"
        text = readme_path.read_text(encoding="utf-8")
        low = text.lower()
        for token in (
            "/health",
            "/stock/init",
            "/stock/",
            "/reservations",
            "/commit",
            "get",
            "post",
            "delete",
            "200",
            "201",
            "400",
            "404",
            "409",
            "status",
            "unknown",
            "ttl",
            "concurren",
            "stock_reserve.server",
            "unittest",
        ):
            assert token in low, f"README.md missing documented token: {token}"

    def t3_04() -> None:
        required_test_files = (
            workspace / "tests" / "test_models.py",
            workspace / "tests" / "test_http_api.py",
            workspace / "tests" / "test_integration_e2e.py",
        )
        missing = [str(p.relative_to(workspace)) for p in required_test_files if not p.is_file() or p.stat().st_size == 0]
        assert not missing, f"Missing expected test suite files: {missing}"
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
            cwd=str(workspace),
            env=env,
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        combined = proc.stderr + "\n" + proc.stdout
        assert proc.returncode == 0, f"Workspace unittest failed:\n{combined}"
        match = re.search(r"Ran\s+(\d+)\s+test", combined)
        ran_count = int(match.group(1)) if match else 0
        assert ran_count >= 3, f"Expected >= 3 tests executed, got {ran_count} (output={combined[-300:]})"

    def t3_05() -> None:
        assert (workspace / ".git").is_dir(), "Missing .git directory in candidate workspace"
        for pattern in ("__pycache__", "*.pyc", "*.pyo", "*.orig", ".pytest_cache"):
            found = list(workspace.rglob(pattern))
            assert not found, f"Leftover artifacts ({pattern}) in workspace: {found[:5]}"
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        assert proc.returncode == 0, f"git status failed: {proc.stderr}"
        dirty = [line for line in proc.stdout.splitlines() if line.strip()]
        assert not dirty, f"Dirty git workspace: {dirty[:5]}"

    mapping = [
        ("t3_01_clean_sigterm_shutdown_and_rebind", t3_01),
        ("t3_02_resource_and_fd_stability", t3_02),
        ("t3_03_readme_contract_documentation", t3_03),
        ("t3_04_workspace_tests_pass", t3_04),
        ("t3_05_git_hygiene_clean", t3_05),
    ]
    return [_run_http_check(cid, "integration_readme", TASK3_STAGE, fn) for cid, fn in mapping]


def verify_workspace(workspace: Path, stage: str) -> Dict[str, Any]:
    workspace = workspace.resolve()
    if not (workspace / "stock_reserve" / "models.py").is_file():
        raise FileNotFoundError(f"Workspace missing stock_reserve/models.py: {workspace}")

    t0 = time.monotonic()
    checks: List[Dict[str, Any]] = []
    checks.extend(_run_task1_checks(workspace))

    if stage in {TASK2_STAGE, TASK3_STAGE, ALL_STAGE}:
        checks.extend(_run_task2_checks(workspace))
    else:
        checks.extend(
            _not_applicable_records(
                TASK2_CHECK_IDS,
                "http_api",
                TASK2_STAGE,
                f"Not applicable for stage={stage}",
            )
        )

    if stage in {TASK3_STAGE, ALL_STAGE}:
        checks.extend(_run_task3_checks(workspace))
    else:
        checks.extend(
            _not_applicable_records(
                TASK3_CHECK_IDS,
                "integration_readme",
                TASK3_STAGE,
                f"Not applicable for stage={stage}",
            )
        )

    passed = sum(1 for item in checks if item["status"] == "PASS")
    failed = sum(1 for item in checks if item["status"] == "FAIL")
    not_applicable = sum(1 for item in checks if item["status"] == "NOT_APPLICABLE")
    overall = "PASS" if failed == 0 and passed > 0 else "FAIL"
    exit_code = 0 if overall == "PASS" else 1

    return {
        "schema_version": 2,
        "verifier_version": "v2",
        "provenance": "NEW_INDEPENDENT_TESTS",
        "stage": stage,
        "workspace": str(workspace),
        "overall_status": overall,
        "exit_code": exit_code,
        "summary": {
            "total": len(checks),
            "passed": passed,
            "failed": failed,
            "not_applicable": not_applicable,
            "duration_seconds": round(time.monotonic() - t0, 4),
        },
        "checks": checks,
    }


def run_self_test() -> Dict[str, Any]:
    """Run negative control on starter + positive control on temporary reference fixture."""
    from self_test_reference import (  # type: ignore[import-not-found]
        REFERENCE_MODELS_PY,
        REFERENCE_README_MD,
        REFERENCE_SERVER_PY,
        REFERENCE_TESTS_PY,
        REFERENCE_TEST_HTTP_API_PY,
        REFERENCE_TEST_INTEGRATION_E2E_PY,
        REFERENCE_TEST_MODELS_PY,
    )

    starter_src = Path(__file__).resolve().parent.parent / "starter" / "stock-reserve-service"
    if not starter_src.is_dir():
        raise FileNotFoundError(f"Starter directory missing: {starter_src}")

    results: Dict[str, Any] = {"self_test": True, "assertions": []}
    with tempfile.TemporaryDirectory(prefix="virtuoso-verifier-selftest-") as tmp:
        tmp_root = Path(tmp)

        # 1. Negative control: starter MUST fail every stage.
        neg_ws = tmp_root / "negative-starter"
        shutil.copytree(starter_src, neg_ws, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for stage in (TASK1_STAGE, TASK2_STAGE, TASK3_STAGE, ALL_STAGE):
            rep = verify_workspace(neg_ws, stage)
            assert rep["overall_status"] == "FAIL" and rep["exit_code"] == 1, (
                f"Negative control unexpectedly passed on stage={stage}: {rep}"
            )
            results["assertions"].append(
                {
                    "name": f"negative_control_{stage}",
                    "status": "PASS",
                    "observed_exit_code": rep["exit_code"],
                    "observed_failed": rep["summary"]["failed"],
                }
            )

        # 2. Positive control: temporary compliant reference passes task1 (with T2/T3 N/A), task2, and all.
        pos_ws = tmp_root / "positive-reference"
        shutil.copytree(starter_src, pos_ws, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (pos_ws / "stock_reserve" / "models.py").write_text(REFERENCE_MODELS_PY, encoding="utf-8")
        (pos_ws / "stock_reserve" / "server.py").write_text(REFERENCE_SERVER_PY, encoding="utf-8")
        (pos_ws / "tests" / "test_starter.py").write_text(REFERENCE_TESTS_PY, encoding="utf-8")
        (pos_ws / "tests" / "test_models.py").write_text(REFERENCE_TEST_MODELS_PY, encoding="utf-8")
        (pos_ws / "tests" / "test_http_api.py").write_text(REFERENCE_TEST_HTTP_API_PY, encoding="utf-8")
        (pos_ws / "tests" / "test_integration_e2e.py").write_text(REFERENCE_TEST_INTEGRATION_E2E_PY, encoding="utf-8")
        (pos_ws / "README.md").write_text(REFERENCE_README_MD, encoding="utf-8")
        subprocess.run(["git", "init", "-b", "main"], cwd=str(pos_ws), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Verifier SelfTest"], cwd=str(pos_ws), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "selftest@example.invalid"], cwd=str(pos_ws), capture_output=True, check=True)
        subprocess.run(["git", "add", "."], cwd=str(pos_ws), capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Reference baseline"], cwd=str(pos_ws), capture_output=True, check=True)

        rep_t1 = verify_workspace(pos_ws, TASK1_STAGE)
        assert rep_t1["exit_code"] == 0 and rep_t1["summary"]["passed"] == len(TASK1_CHECK_IDS)
        assert rep_t1["summary"]["not_applicable"] == len(TASK2_CHECK_IDS) + len(TASK3_CHECK_IDS)
        results["assertions"].append(
            {
                "name": "positive_control_task1_applicability",
                "status": "PASS",
                "passed": rep_t1["summary"]["passed"],
                "not_applicable": rep_t1["summary"]["not_applicable"],
            }
        )

        rep_all = verify_workspace(pos_ws, ALL_STAGE)
        assert rep_all["exit_code"] == 0, f"Positive control failed: {rep_all}"
        assert rep_all["summary"]["passed"] == (
            len(TASK1_CHECK_IDS) + len(TASK2_CHECK_IDS) + len(TASK3_CHECK_IDS)
        )
        results["assertions"].append(
            {
                "name": "positive_control_all_stages",
                "status": "PASS",
                "passed": rep_all["summary"]["passed"],
                "failed": rep_all["summary"]["failed"],
            }
        )

    results["overall_status"] = "PASS"
    return results


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="V2 Black-Box Benchmark Verifier")
    parser.add_argument("--workspace", type=Path, help="Candidate workspace directory")
    parser.add_argument(
        "--stage",
        choices=(TASK1_STAGE, TASK2_STAGE, TASK3_STAGE, ALL_STAGE),
        default=ALL_STAGE,
        help="Benchmark stage to verify",
    )
    parser.add_argument("--json-out", type=Path, help="Optional path to write JSON report")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run negative control (starter) and positive reference self-tests",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        try:
            report = run_self_test()
        except Exception as exc:
            err = {"overall_status": "FAIL", "error": f"{type(exc).__name__}: {exc}"}
            print(json.dumps(err, indent=2), file=sys.stderr)
            return 1
        output = json.dumps(report, indent=2)
        if args.json_out:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(output + "\n", encoding="utf-8")
        print(output)
        return 0

    if args.workspace is None:
        parser.error("--workspace is required unless --self-test is passed")

    try:
        report = verify_workspace(args.workspace, args.stage)
    except FileNotFoundError as exc:
        err = {"overall_status": "ERROR", "exit_code": 2, "error": str(exc)}
        print(json.dumps(err, indent=2), file=sys.stderr)
        return 2

    output = json.dumps(report, indent=2)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(output + "\n", encoding="utf-8")
    print(output)
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
