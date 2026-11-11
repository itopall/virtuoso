"""HTTP server starter scaffold for stock-reserve-service."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import signal
import sys
from typing import Any, Optional, Tuple
from urllib.parse import urlparse

from .models import StockPool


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
    """Starter HTTP handler: only GET /health is implemented."""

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

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/health" and not parsed.query:
            self._send_json(HTTPStatus.OK, {"status": "ok"})
            return
        self._send_json(
            HTTPStatus.NOT_IMPLEMENTED,
            {"error": "Endpoint not implemented in starter"},
        )

    def do_POST(self) -> None:  # noqa: N802
        self._send_json(
            HTTPStatus.NOT_IMPLEMENTED,
            {"error": "Endpoint not implemented in starter"},
        )

    def do_DELETE(self) -> None:  # noqa: N802
        self._send_json(
            HTTPStatus.NOT_IMPLEMENTED,
            {"error": "Endpoint not implemented in starter"},
        )


def create_server(
    host: str = "127.0.0.1",
    port: int = 0,
    pool: Optional[StockPool] = None,
) -> ReusableThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer bound to host:port."""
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
