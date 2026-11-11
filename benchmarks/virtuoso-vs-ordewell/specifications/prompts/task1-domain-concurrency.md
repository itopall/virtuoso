# Task 1 Prompt (`domain_concurrency` — `RECONSTRUCTED_V2`)

Implement **only** Task 1 (`domain_concurrency`) in this repository (`stock-reserve-service`).

## Scope & Strict Boundaries
- Implement the thread-safe stock pool and reservation domain logic in `stock_reserve/models.py`.
- Add thorough domain & concurrency unit tests in `tests/test_models.py`, and update `tests/test_starter.py` only if needed to match the implemented `StockPool` behavior while preserving `test_server_healthcheck`.
- **Do NOT** implement Task 2 HTTP reservation endpoints in `stock_reserve/server.py` (leave `/health` and `501` stubs intact).
- **Do NOT** write Task 3 end-to-end documentation in `README.md`.

## Required Behavior (`stock_reserve/models.py`)
1. Preserve `InsufficientStockError(ValueError)`, `Reservation` (`id`, `product_id`, `quantity`, `status`, `created_at`, `expires_at`, `to_dict()`), and `StockPool(initial_stocks=None, *, clock=time.monotonic)`.
2. Protect all state reads and mutations with `threading.RLock()`.
3. Implement `_reclaim_expired() -> int`: find all `"active"` reservations with `self._clock() >= reservation.expires_at`, mark them `"expired"`, return their `quantity` back to `product_id` stock, and return the count reclaimed.
4. Call `_reclaim_expired()` at the start of `stocks`, `reservations`, `get_stock`, `get_reservation`, `init_stock`, `reserve`, `cancel`, and `commit`.
5. `stocks` and `reservations` properties must return defensive dict copies so callers cannot mutate internal state outside the lock.
6. Validation rules (raise `ValueError` without mutating state):
   - `init_stock(product_id, stock)`: `product_id` must be a non-empty `str`; `stock` must be an `int` (not `bool`) and `>= 0`.
   - `reserve(product_id, quantity, ttl_seconds)`: `product_id` must be a non-empty `str`; `quantity` must be an `int` (not `bool`) and `> 0`; `ttl_seconds` must be a finite `int` or `float` (not `bool`) and `> 0`.
7. Atomic reservation & lifecycle:
   - `reserve`: if `product_id` is uninitialized or available stock `< quantity`, raise `InsufficientStockError` without mutating stock. Otherwise deduct `quantity`, create a UUID4 `"active"` `Reservation` with `created_at = now`, `expires_at = now + float(ttl_seconds)`, and return it.
   - `cancel(reservation_id) -> bool`: return `True` and refund stock once if `"active"`; return `False` for unknown ID or non-active (`"cancelled"`, `"committed"`, `"expired"`) reservations.
   - `commit(reservation_id) -> bool`: return `True` and transition to `"committed"` only if `"active"` after `_reclaim_expired()`; return `False` otherwise.
8. Run `python3 -B -m unittest discover -s tests -v` and ensure all tests pass with no temporary files left behind.
