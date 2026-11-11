# Stock Reserve Service (Starter — V2 Benchmark Fixture)

> **Provenance:** `RECONSTRUCTED_V2` neutral starter skeleton for the Virtuoso vs Ordewell benchmark. This is **not** the lost V1 `6f41fcf1...` repository.

Standard-library Python (`>= 3.10`, zero external dependencies) starter repository for an in-memory stock reservation service.

## Layout

- `stock_reserve/models.py` — Domain types (`Reservation`, `InsufficientStockError`, `StockPool` interface stubs).
- `stock_reserve/server.py` — HTTP server scaffold (`GET /health` implemented; reservation/stock routes return `501 Not Implemented` in starter).
- `tests/test_starter.py` — Public starter smoke tests.

## Running Starter Tests

```bash
python3 -B -m unittest discover -s tests -v
```
