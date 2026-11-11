# Task 2 Prompt (`http_api` — `RECONSTRUCTED_V2`)

Implement **only** Task 2 (`http_api`) on top of the accepted Task 1 `stock_reserve/models.py` domain layer.

## Scope & Strict Boundaries
- Implement the REST HTTP API in `stock_reserve/server.py` using standard-library `http.server.ThreadingHTTPServer` backed by `StockPool`.
- Add HTTP API unit tests in `tests/test_http_api.py`, and update `tests/test_starter.py` (update or replace `test_unimplemented_reservation_endpoint_returns_501` so it matches the implemented `POST /reservations` contract instead of expecting `501`, while preserving `test_server_healthcheck`).
- **Do NOT** modify the Task 1 domain semantics unless fixing an uncovered edge case without breaking Task 1 contracts.
- **Do NOT** write Task 3 full integration tests (`tests/test_integration_e2e.py`) or rewrite `README.md` documentation yet.

## Required HTTP Contract (`stock_reserve/server.py`)
All responses MUST set `Content-Type: application/json`. Error responses MUST return `{"error": "<message>"}`.

1. `GET /health` -> `200` `{"status": "ok"}` (reject query parameters with `400`).
2. `POST /stock/init` -> JSON body `{"product_id": str, "stock": int}` -> `200` `{"product_id": str, "stock": int}`. Invalid JSON, unknown/missing fields, wrong types, or `stock < 0` -> `400`.
3. `GET /stock/{product_id}` -> `200` `{"product_id": str, "available": int}` or `404` if product is uninitialized (reject query parameters with `400`).
4. `POST /reservations` -> JSON body `{"product_id": str, "quantity": int, "ttl_seconds": number}` -> `201` with Reservation JSON (`id`, `product_id`, `quantity`, `status`, `created_at`, `expires_at`). Malformed JSON, unknown/missing fields, invalid types, `quantity <= 0`, or `ttl_seconds <= 0` -> `400`. Insufficient stock or uninitialized product -> `409`.
5. `GET /reservations` -> optional query param `status` in `{"active", "cancelled", "committed", "expired"}` -> `200` `{"reservations": [...]}`. **Any unknown query parameter or invalid `status` value MUST return `400`.**
6. `GET /reservations/{id}` -> `200` Reservation JSON or `404` if not found (reject query parameters with `400`).
7. `POST /reservations/{id}/commit` -> `200` Reservation JSON (`status="committed"`), `404` if unknown ID, `409` if already `"committed"`, `"cancelled"`, or `"expired"`.
8. `DELETE /reservations/{id}` -> `200` Reservation JSON (`status="cancelled"`), `404` if unknown ID, `409` if already `"committed"`, `"cancelled"`, or `"expired"`.
9. Unknown paths -> `404` `{"error": "Not found"}`.
10. Preserve `ReusableThreadingHTTPServer` (`allow_reuse_address = True`) and clean `SIGTERM`/`SIGINT` shutdown (`server_close()`).
11. Run `python3 -B -m unittest discover -s tests -v` and ensure all tests pass cleanly.
