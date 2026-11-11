# Task 3 Prompt (`integration_readme` — `RECONSTRUCTED_V2`)

Implement Task 3 (`integration_readme`) on top of the accepted Task 1 and Task 2 deliverables.

## Scope & Deliverables
1. Create `tests/test_integration_e2e.py` exercising the running HTTP server over real `127.0.0.1` TCP sockets:
   - Full lifecycle (`POST /stock/init` -> `POST /reservations` -> `GET /reservations?status=active` -> `POST /reservations/{id}/commit` and `DELETE /reservations/{id}` -> `GET /stock/{product_id}`).
   - TTL expiration via short HTTP TTL (`ttl_seconds`) confirming expired holds reclaim stock and reject subsequent commit/delete with `409`.
   - Concurrent HTTP reservation contention via threads verifying exact conservation of stock without oversell.
   - Subprocess server startup, `SIGTERM` clean shutdown within 2 seconds, and immediate port rebind (`SO_REUSEADDR`).
2. Update `README.md` with accurate, complete API documentation:
   - All endpoints, request/response JSON schemas, HTTP status codes (`200`, `201`, `400`, `404`, `409`), strict query parameter rejection (`400` on unknown query parameters), TTL & concurrency behavior, and commands to run the server and test suite.
3. Verify repository cleanliness (`python3 -B -m unittest discover -s tests -v` passes with zero leftover temporary files or `.pyc` artifacts).
