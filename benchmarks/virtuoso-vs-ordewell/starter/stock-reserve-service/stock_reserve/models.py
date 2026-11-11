"""Domain models and concurrency interface for stock reservation (Starter Stubs)."""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Callable, Dict, Optional


VALID_RESERVATION_STATUSES = frozenset({"active", "cancelled", "committed", "expired"})


class InsufficientStockError(ValueError):
    """Raised when requested reservation quantity exceeds available stock."""


@dataclass(frozen=True)
class Reservation:
    """Immutable snapshot of a stock reservation."""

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


class StockPool:
    """Thread-safe in-memory stock pool and reservation lifecycle manager.

    Starter skeleton: implementations are intentionally unimplemented and raise
    NotImplementedError until Task 1 (domain_concurrency) is completed.
    """

    def __init__(
        self,
        initial_stocks: Optional[Dict[str, int]] = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._stocks: Dict[str, int] = {}
        self._reservations: Dict[str, Reservation] = {}
        if initial_stocks is not None:
            for product_id, stock in initial_stocks.items():
                self.init_stock(product_id, stock)

    @property
    def stocks(self) -> Dict[str, int]:
        """Return a defensive snapshot of available stocks after reclaiming expired holds."""
        raise NotImplementedError("Task 1: implement StockPool.stocks")

    @property
    def reservations(self) -> Dict[str, Reservation]:
        """Return a defensive snapshot of reservations after reclaiming expired holds."""
        raise NotImplementedError("Task 1: implement StockPool.reservations")

    def init_stock(self, product_id: str, stock: int) -> None:
        """Initialize or reset available stock for a product (stock >= 0)."""
        raise NotImplementedError("Task 1: implement StockPool.init_stock")

    def get_stock(self, product_id: str) -> Optional[int]:
        """Return available stock for product_id after reclaiming expired holds, or None."""
        raise NotImplementedError("Task 1: implement StockPool.get_stock")

    def get_reservation(self, reservation_id: str) -> Optional[Reservation]:
        """Return a reservation snapshot after reclaiming expired holds, or None."""
        raise NotImplementedError("Task 1: implement StockPool.get_reservation")

    def reserve(self, product_id: str, quantity: int, ttl_seconds: float) -> Reservation:
        """Atomically reserve quantity (> 0) for ttl_seconds (> 0), or raise."""
        raise NotImplementedError("Task 1: implement StockPool.reserve")

    def cancel(self, reservation_id: str) -> bool:
        """Atomically cancel an active reservation and refund stock once."""
        raise NotImplementedError("Task 1: implement StockPool.cancel")

    def commit(self, reservation_id: str) -> bool:
        """Atomically commit a non-expired active reservation."""
        raise NotImplementedError("Task 1: implement StockPool.commit")

    def _reclaim_expired(self) -> int:
        """Expire active reservations past expires_at and return count reclaimed."""
        raise NotImplementedError("Task 1: implement StockPool._reclaim_expired")
