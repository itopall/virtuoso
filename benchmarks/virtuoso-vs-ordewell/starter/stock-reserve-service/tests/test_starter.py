"""Public starter smoke tests for stock-reserve-service."""

from http.client import HTTPConnection
import json
import threading
import unittest

from stock_reserve.models import InsufficientStockError, Reservation, StockPool
from stock_reserve.server import create_server


class StarterSmokeTests(unittest.TestCase):
    def test_domain_models_and_stubs_exist(self) -> None:
        self.assertTrue(issubclass(InsufficientStockError, ValueError))
        res = Reservation(
            id="res_1",
            product_id="SKU-1",
            quantity=2,
            status="active",
            created_at=1.0,
            expires_at=6.0,
        )
        self.assertEqual(res.product_id, "SKU-1")
        pool = StockPool()
        with self.assertRaises(NotImplementedError):
            pool.init_stock("SKU-1", 5)

    def test_server_healthcheck(self) -> None:
        try:
            server = create_server("127.0.0.1", 0)
        except PermissionError:
            self.skipTest("socket creation is not permitted in this environment")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("Content-Type"), "application/json")
            self.assertEqual(body, {"status": "ok"})
            conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_unimplemented_reservation_endpoint_returns_501(self) -> None:
        try:
            server = create_server("127.0.0.1", 0)
        except PermissionError:
            self.skipTest("socket creation is not permitted in this environment")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request(
                "POST",
                "/reservations",
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 501)
            conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
