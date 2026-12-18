"""Looks up API keys without touching the database on most requests.

All active keys are reloaded every few seconds, so a revoked key stops working within
one refresh interval on every replica. A key created on another replica since the last
reload is looked up directly, with a cap on how many such misses reach the database, so
a flood of made-up key ids cannot overload it.

If the database goes away, keys already in the cache keep working for a grace period
(degraded mode) and unknown keys are refused. The gateway fails closed: it never lets a
key through that it could not check.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from .limits import TokenBucket
from .records import KeyRecord
from .store import Store, StoreUnavailable


class KeyCache:
    def __init__(
        self,
        store: Store,
        grace_seconds: float,
        negative_ttl_seconds: float = 5.0,
        miss_lookups_per_second: float = 50.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._store = store
        self._grace = grace_seconds
        self._negative_ttl = negative_ttl_seconds
        self._clock = clock
        self._keys: dict[str, KeyRecord] = {}
        self._negative: dict[str, float] = {}
        self._miss_bucket = TokenBucket(miss_lookups_per_second, miss_lookups_per_second * 2, clock)
        self.last_success: float | None = None
        self.degraded = False

    @property
    def loaded(self) -> bool:
        return self.last_success is not None

    def within_grace(self) -> bool:
        if self.last_success is None:
            return False
        return self._clock() - self.last_success <= self._grace

    async def refresh(self) -> None:
        try:
            keys = await self._store.active_keys()
        except StoreUnavailable:
            self.degraded = True
            raise
        self._keys = {k.key_id: k for k in keys}
        now = self._clock()
        self._negative = {k: exp for k, exp in self._negative.items() if exp > now}
        self.last_success = now
        self.degraded = False

    def forget(self, key_id: str) -> None:
        """Drop a key at once, for example right after it is revoked on this replica."""
        self._keys.pop(key_id, None)
        self._negative[key_id] = self._clock() + self._negative_ttl

    def remember(self, record: KeyRecord) -> None:
        if record.active:
            self._keys[record.key_id] = record
            self._negative.pop(record.key_id, None)

    async def get(self, key_id: str) -> KeyRecord | None:
        """The active key with this id, or None if there is none.

        Raises StoreUnavailable when the answer cannot be known: the database is down
        and the key is not cached, or the cache is older than the grace period.
        """
        record = self._keys.get(key_id)
        if record is not None:
            if self.degraded and not self.within_grace():
                raise StoreUnavailable("key cache is older than the degraded-mode grace period")
            return record
        now = self._clock()
        expires = self._negative.get(key_id)
        if expires is not None and expires > now:
            return None
        if self.degraded:
            raise StoreUnavailable("key store unavailable and key not cached")
        if not self._miss_bucket.try_take():
            return None
        record = await self._store.get_key(key_id)
        if record is None or not record.active:
            self._negative[key_id] = now + self._negative_ttl
            return None
        self._keys[key_id] = record
        return record
