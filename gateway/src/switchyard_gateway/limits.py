"""Rate limits and daily budgets, checked in memory on the request path.

Rate limits use a token bucket per key on each replica, sized to the key's limit divided
by the number of live replicas. Budgets use a cached spend total per key, refreshed from
the database every few seconds, plus whatever this replica has spent but not yet written.

Both are approximate on purpose: nothing on the hot path waits on the database. A key can
overspend its daily budget by at most its spend rate times the refresh interval. Exact
limits would need a shared counter such as Redis; see docs/adr/0003-limits-in-memory.md.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime


class TokenBucket:
    def __init__(self, rate_per_second: float, capacity: float, clock: Callable[[], float]):
        self.rate = rate_per_second
        self.capacity = capacity
        self.tokens = capacity
        self.updated = clock()
        self._clock = clock

    def _refill(self) -> None:
        now = self._clock()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now

    def try_take(self, amount: float = 1.0) -> bool:
        self._refill()
        if self.tokens >= amount:
            self.tokens -= amount
            return True
        return False

    def seconds_until(self, amount: float = 1.0) -> float:
        self._refill()
        if self.tokens >= amount or self.rate <= 0:
            return 0.0
        return (amount - self.tokens) / self.rate


class RateLimiter:
    """Requests-per-minute limits per key, shared fairly across live replicas."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._buckets: dict[str, tuple[int, int, TokenBucket]] = {}
        self.replicas = 1

    def set_replicas(self, count: int) -> None:
        self.replicas = max(1, count)

    def check(self, key_id: str, rpm: int) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds)."""
        share = rpm / self.replicas
        entry = self._buckets.get(key_id)
        if entry is None or entry[0] != rpm or entry[1] != self.replicas:
            capacity = max(1.0, share)
            bucket = TokenBucket(share / 60.0, capacity, self._clock)
            self._buckets[key_id] = (rpm, self.replicas, bucket)
        else:
            bucket = entry[2]
        if bucket.try_take():
            return True, 0.0
        return False, max(1.0, math.ceil(bucket.seconds_until()))


class BudgetTracker:
    """Today's spend per key: the database total plus spend not yet flushed."""

    def __init__(self) -> None:
        self.day: date = datetime.now(UTC).date()
        self._settled: dict[str, float] = {}
        self._pending: dict[str, float] = {}
        # What batches sent but not yet counted could still cost, per key. Not reset at
        # midnight: a batch sent late in the day is charged to the day its results arrive.
        self._reserved: dict[str, float] = {}
        # The same for batches on their way to the provider, which the database can't know yet.
        self._held: dict[str, float] = {}

    def _roll(self, today: date) -> None:
        if today != self.day:
            self.day = today
            self._settled.clear()
            self._pending.clear()

    def spent(self, key_id: str, today: date | None = None) -> float:
        self._roll(today or datetime.now(UTC).date())
        return self._settled.get(key_id, 0.0) + self._pending.get(key_id, 0.0)

    def committed(self, key_id: str, today: date | None = None) -> float:
        """Today's spend plus the most that open batches can still add to it."""
        open_batches = self._reserved.get(key_id, 0.0) + self._held.get(key_id, 0.0)
        return self.spent(key_id, today) + open_batches

    def allows(self, key_id: str, budget: float | None, today: date | None = None) -> bool:
        if budget is None:
            return True
        return self.committed(key_id, today) < budget

    def reserve(self, key_id: str, amount: float) -> None:
        if amount > 0:
            self._reserved[key_id] = self._reserved.get(key_id, 0.0) + amount

    def release(self, key_id: str, amount: float) -> None:
        self._take(self._reserved, key_id, amount)

    @contextmanager
    def holding(self, key_id: str, amount: float) -> Iterator[None]:
        """Set an amount aside while a batch is being sent, until it is reserved or has failed.

        Enter this right after the budget check, with no await in between: a second batch sent
        in the same moment then sees what the first one may cost.
        """
        self._held[key_id] = self._held.get(key_id, 0.0) + amount
        try:
            yield
        finally:
            self._take(self._held, key_id, amount)

    @staticmethod
    def _take(amounts: dict[str, float], key_id: str, amount: float) -> None:
        left = amounts.get(key_id, 0.0) - amount
        if left > 1e-12:
            amounts[key_id] = left
        else:
            amounts.pop(key_id, None)

    def set_reserved(self, totals: dict[str, float]) -> None:
        """Replace reservations with the database's view of open batches."""
        self._reserved = {k: v for k, v in totals.items() if v > 0}

    def add_pending(self, key_id: str, cost: float, day: date) -> None:
        self._roll(datetime.now(UTC).date())
        if day == self.day and cost > 0:
            self._pending[key_id] = self._pending.get(key_id, 0.0) + cost

    def mark_flushed(self, flushed: dict[str, float], day: date) -> None:
        """Move flushed spend from pending to settled until the next refresh."""
        if day != self.day:
            return
        for key_id, cost in flushed.items():
            self._pending[key_id] = max(0.0, self._pending.get(key_id, 0.0) - cost)
            self._settled[key_id] = self._settled.get(key_id, 0.0) + cost

    def refresh(self, totals: dict[str, float], day: date) -> None:
        """Replace settled totals with the database's view of the day."""
        self._roll(day)
        if day == self.day:
            self._settled = dict(totals)


def seconds_until_utc_midnight(now: datetime | None = None) -> int:
    now = now or datetime.now(UTC)
    tomorrow = datetime(now.year, now.month, now.day, tzinfo=UTC).timestamp() + 86_400
    return max(1, int(tomorrow - now.timestamp()))
