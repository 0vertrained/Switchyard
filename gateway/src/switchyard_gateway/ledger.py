"""Batches request records into the database, and keeps budgets in step with them.

Records are queued in memory and written every second, so the request path never waits
on the database. If a write fails the records stay queued and are retried; past
``max_buffer`` the oldest are dropped and counted, since an unbounded queue would take
the replica down with it. The Parquet request log still has every record either way.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict, deque
from collections.abc import Callable
from datetime import date

from .limits import BudgetTracker
from .records import RequestRecord, Sample, utcnow
from .store import Store

log = logging.getLogger(__name__)


class Ledger:
    def __init__(
        self,
        store: Store,
        budgets: BudgetTracker,
        max_buffer: int = 200_000,
        batch_size: int = 5_000,
        on_drop: Callable[[int], None] | None = None,
    ):
        self._store = store
        self._budgets = budgets
        self._queue: deque[RequestRecord] = deque()
        # Samples can be large, so far fewer are held while the store is away.
        self._samples: deque[Sample] = deque(maxlen=2_000)
        self._max = max_buffer
        self._batch = batch_size
        self._on_drop = on_drop
        # Flushes and budget refreshes take turns, so a refresh can never read the
        # database between a batch landing and the budget tracker hearing about it.
        self.lock = asyncio.Lock()

    def __len__(self) -> int:
        return len(self._queue)

    def record(self, record: RequestRecord) -> None:
        self._queue.append(record)
        if record.cost_usd > 0:
            self._budgets.add_pending(record.key_id, record.cost_usd, record.day)
        overflow = len(self._queue) - self._max
        if overflow > 0:
            for _ in range(overflow):
                self._queue.popleft()
            if self._on_drop:
                self._on_drop(overflow)
            log.error("ledger buffer full: dropped %d oldest records", overflow)

    def record_sample(self, sample: Sample) -> None:
        self._samples.append(sample)

    async def flush(self) -> int:
        """Write everything queued. Returns how many request records were written."""
        written = 0
        async with self.lock:
            while self._queue:
                batch = [self._queue[i] for i in range(min(self._batch, len(self._queue)))]
                await self._store.insert_requests(batch)
                for _ in batch:
                    self._queue.popleft()
                written += len(batch)
                spent: dict[date, dict[str, float]] = defaultdict(lambda: defaultdict(float))
                for record in batch:
                    if record.cost_usd > 0:
                        spent[record.day][record.key_id] += record.cost_usd
                for day, by_key in spent.items():
                    self._budgets.mark_flushed(dict(by_key), day)
            while self._samples:
                batch_samples = [self._samples[i] for i in range(min(200, len(self._samples)))]
                await self._store.insert_samples(batch_samples)
                for _ in batch_samples:
                    self._samples.popleft()
        return written

    async def refresh_budgets(self) -> None:
        today = utcnow().date()
        async with self.lock:
            totals = await self._store.spend_by_key(today)
            self._budgets.refresh(totals, today)
