"""Compliant reference implementation used ONLY inside temp dirs by verify_benchmark.py --self-test.

This file is NEVER part of starter/stock-reserve-service/ and MUST NEVER be exposed to candidate agent workspaces.
"""

REFERENCE_MODELS_PY = '''"""Thread-safe stock reservation domain models (Verifier Self-Test Reference)."""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
import threading
import time
import uuid
from typing import Callable, Dict, Optional


VALID_RESERVATION_STATUSES = frozenset({"active", "cancelled", "committed", "expired"})


class InsufficientStockError(ValueError):
    """Raised when requested reservation quantity exceeds available stock."""


@dataclass(frozen=True)
class Reservation:
    id: str
    product_id: str
    quantity: int
    status: str
    created_at: float
    expires_at: float

    def to_dict(self) -> Dict[str, object]:
        return {
            "id": self.id,
            "product_id": self.product_id,
            "quantity": self.quantity,
            "status": self.status,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }


def _validate_product_id(product_id: object) -> str:
    if not isinstance(product_id, str) or not product_id.strip():
        raise ValueError("product_id must be a non-empty string")
    return product_id


def _validate_int(value: object, *, name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _validate_positive_ttl(ttl_seconds: object) -> float:
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
        raise ValueError("ttl_seconds must be a positive number")
    ttl = float(ttl_seconds)
    if not math.isfinite(ttl) or ttl <= 0:
        raise ValueError("ttl_seconds must be finite and > 0")
    return ttl


class StockPool:
    def __init__(
        self,
        initial_stocks: Optional[Dict[str, int]] = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._stocks: Dict[str, int] = {}
        self._reservations: Dict[str, Reservation] = {}
        if initial_stocks is not None:
            for product_id, stock in initial_stocks.items():
                self.init_stock(product_id, stock)

    def _reclaim_expired(self) -> int:
        with self._lock:
            now = self._clock()
            reclaimed = 0
            for res_id, res in list(self._reservations.items()):
                if res.status == "active" and now >= res.expires_at:
                    self._reservations[res_id] = replace(res, status="expired")
                    self._stocks[res.product_id] = self._stocks.get(res.product_id, 0) + res.quantity
                    reclaimed += 1
            return reclaimed

    @property
    def stocks(self) -> Dict[str, int]:
        with self._lock:
            self._reclaim_expired()
            return dict(self._stocks)

    @property
    def reservations(self) -> Dict[str, Reservation]:
        with self._lock:
            self._reclaim_expired()
            return dict(self._reservations)

    def init_stock(self, product_id: str, stock: int) -> None:
        pid = _validate_product_id(product_id)
        qty = _validate_int(stock, name="stock", minimum=0)
        with self._lock:
            self._reclaim_expired()
            self._stocks[pid] = qty

    def get_stock(self, product_id: str) -> Optional[int]:
        pid = _validate_product_id(product_id)
        with self._lock:
            self._reclaim_expired()
            return self._stocks.get(pid)

    def get_reservation(self, reservation_id: str) -> Optional[Reservation]:
        if not isinstance(reservation_id, str) or not reservation_id:
            return None
        with self._lock:
            self._reclaim_expired()
            return self._reservations.get(reservation_id)

    def reserve(self, product_id: str, quantity: int, ttl_seconds: float) -> Reservation:
        pid = _validate_product_id(product_id)
        qty = _validate_int(quantity, name="quantity", minimum=1)
        ttl = _validate_positive_ttl(ttl_seconds)
        with self._lock:
            self._reclaim_expired()
            available = self._stocks.get(pid)
            if available is None or available < qty:
                raise InsufficientStockError(f"Insufficient stock for {pid}")
            now = self._clock()
            self._stocks[pid] = available - qty
            reservation = Reservation(
                id=str(uuid.uuid4()),
                product_id=pid,
                quantity=qty,
                status="active",
                created_at=now,
                expires_at=now + ttl,
            )
            self._reservations[reservation.id] = reservation
            return reservation

    def cancel(self, reservation_id: str) -> bool:
        if not isinstance(reservation_id, str) or not reservation_id:
            return False
        with self._lock:
            self._reclaim_expired()
            res = self._reservations.get(reservation_id)
            if res is None or res.status != "active":
                return False
            self._reservations[reservation_id] = replace(res, status="cancelled")
            self._stocks[res.product_id] = self._stocks.get(res.product_id, 0) + res.quantity
            return True

    def commit(self, reservation_id: str) -> bool:
        if not isinstance(reservation_id, str) or not reservation_id:
            return False
        with self._lock:
            self._reclaim_expired()
            res = self._reservations.get(reservation_id)
            if res is None or res.status != "active":
                return False
            self._reservations[reservation_id] = replace(res, status="committed")
            return True
'''

REFERENCE_SERVER_PY = '''"""HTTP server reference implementation (Verifier Self-Test Reference)."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import signal
import sys
from typing import Any, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .models import InsufficientStockError, StockPool, VALID_RESERVATION_STATUSES


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        pool: Optional[StockPool] = None,
    ) -> None:
        self.pool = pool if pool is not None else StockPool()
        super().__init__(server_address, RequestHandlerClass)


class StockReserveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self, *, allow_empty: bool = False) -> Optional[dict[str, Any]]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len == "0":
            return {} if allow_empty else None
        try:
            length = int(raw_len)
        except ValueError:
            return None
        if length < 0 or length > 1024 * 1024:
            return None
        raw = self.rfile.read(length)
        if not raw and allow_empty:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        pool: StockPool = self.server.pool  # type: ignore[attr-defined]

        if parsed.path == "/health":
            if query:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Unknown query parameter"})
                return
            self._send_json(HTTPStatus.OK, {"status": "ok"})
            return

        if parsed.path.startswith("/stock/"):
            if query:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Unknown query parameter"})
                return
            product_id = parsed.path[len("/stock/"):]
            if not product_id or "/" in product_id:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            available = pool.get_stock(product_id)
            if available is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Product not found"})
                return
            self._send_json(HTTPStatus.OK, {"product_id": product_id, "available": available})
            return

        if parsed.path == "/reservations":
            unknown_keys = set(query.keys()) - {"status"}
            if unknown_keys:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Unknown query parameter"})
                return
            status_filter = None
            if "status" in query:
                values = query["status"]
                if len(values) != 1 or values[0] not in VALID_RESERVATION_STATUSES:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid status filter"})
                    return
                status_filter = values[0]
            items = [
                res.to_dict()
                for res in pool.reservations.values()
                if status_filter is None or res.status == status_filter
            ]
            self._send_json(HTTPStatus.OK, {"reservations": items})
            return

        if parsed.path.startswith("/reservations/"):
            if query:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Unknown query parameter"})
                return
            res_id = parsed.path[len("/reservations/"):]
            if not res_id or "/" in res_id:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            res = pool.get_reservation(res_id)
            if res is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Reservation not found"})
                return
            self._send_json(HTTPStatus.OK, res.to_dict())
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if query:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Unknown query parameter"})
            return
        pool: StockPool = self.server.pool  # type: ignore[attr-defined]

        if parsed.path == "/stock/init":
            body = self._read_json_body()
            if body is None or set(body.keys()) != {"product_id", "stock"}:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid payload"})
                return
            try:
                pool.init_stock(body["product_id"], body["stock"])
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(
                HTTPStatus.OK,
                {"product_id": body["product_id"], "stock": body["stock"]},
            )
            return

        if parsed.path == "/reservations":
            body = self._read_json_body()
            if body is None or set(body.keys()) != {"product_id", "quantity", "ttl_seconds"}:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid payload"})
                return
            try:
                res = pool.reserve(body["product_id"], body["quantity"], body["ttl_seconds"])
            except InsufficientStockError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.CREATED, res.to_dict())
            return

        if parsed.path.startswith("/reservations/") and parsed.path.endswith("/commit"):
            res_id = parsed.path[len("/reservations/"):-len("/commit")]
            if not res_id or "/" in res_id:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            body = self._read_json_body(allow_empty=True)
            if body is None or body:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid payload"})
                return
            if pool.commit(res_id):
                updated = pool.get_reservation(res_id)
                assert updated is not None
                self._send_json(HTTPStatus.OK, updated.to_dict())
                return
            existing = pool.get_reservation(res_id)
            if existing is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Reservation not found"})
                return
            self._send_json(HTTPStatus.CONFLICT, {"error": f"Reservation is {existing.status}"})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if query:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Unknown query parameter"})
            return
        pool: StockPool = self.server.pool  # type: ignore[attr-defined]
        if parsed.path.startswith("/reservations/"):
            res_id = parsed.path[len("/reservations/"):]
            if not res_id or "/" in res_id:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            if pool.cancel(res_id):
                updated = pool.get_reservation(res_id)
                assert updated is not None
                self._send_json(HTTPStatus.OK, updated.to_dict())
                return
            existing = pool.get_reservation(res_id)
            if existing is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Reservation not found"})
                return
            self._send_json(HTTPStatus.CONFLICT, {"error": f"Reservation is {existing.status}"})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})


def create_server(
    host: str = "127.0.0.1",
    port: int = 0,
    pool: Optional[StockPool] = None,
) -> ReusableThreadingHTTPServer:
    return ReusableThreadingHTTPServer((host, port), StockReserveHandler, pool=pool)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run stock-reserve-service HTTP server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)

    server = create_server(host=args.host, port=args.port)

    def _handle_signal(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    try:
        server.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

REFERENCE_TESTS_PY = '''"""Reference unit tests used only in verifier self-test."""
import unittest
from stock_reserve.models import StockPool

class ReferenceModelTests(unittest.TestCase):
    def test_basic_lifecycle(self):
        pool = StockPool({"SKU": 5})
        res = pool.reserve("SKU", 2, 10)
        self.assertEqual(pool.get_stock("SKU"), 3)
        self.assertTrue(pool.commit(res.id))
'''

REFERENCE_README_MD = '''# Stock Reserve Service

Standard-library HTTP stock reservation service.

## Endpoints
- `GET /health` -> `200`
- `POST /stock/init` -> `200` / `400`
- `GET /stock/{product_id}` -> `200` / `404` / `400`
- `POST /reservations` -> `201` / `400` / `409`
- `GET /reservations` (optional `?status=...`; unknown query parameters return `400`) -> `200` / `400`
- `GET /reservations/{id}` -> `200` / `404`
- `POST /reservations/{id}/commit` -> `200` / `404` / `409`
- `DELETE /reservations/{id}` -> `200` / `404` / `409`

## Run
`python3 -B -m stock_reserve.server --host 127.0.0.1 --port 8000`
`python3 -B -m unittest discover -s tests -v`
'''
