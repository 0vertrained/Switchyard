"""The storage interface the gateway depends on."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Protocol

from ..records import BatchRecord, KeyRecord, RequestRecord, Sample

# The fields of a key that can change after it is made. Who it belongs to and whether it is
# sensitive cannot: a key that should be sensitive is revoked and made again.
KEY_CHANGES = frozenset({"allowed_models", "rpm", "daily_budget_usd", "sample_rate", "redact"})


class StoreUnavailable(RuntimeError):
    """The store could not be reached. The gateway keeps serving from its caches."""


class Store(Protocol):
    async def start(self) -> None: ...

    async def close(self) -> None: ...

    async def get_key(self, key_id: str) -> KeyRecord | None: ...

    async def active_keys(self) -> list[KeyRecord]: ...

    async def list_keys(self) -> list[KeyRecord]: ...

    async def create_key(self, record: KeyRecord, actor: str) -> None:
        """Store a new key and its audit entry together."""
        ...

    async def revoke_key(self, key_id: str, actor: str) -> bool:
        """Revoke an active key and write its audit entry together. False if none."""
        ...

    async def update_key(
        self, key_id: str, changes: dict[str, Any], actor: str
    ) -> KeyRecord | None:
        """Change an active key's limits, writing the audit entry in the same transaction.
        Only the fields in KEY_CHANGES may change. None if there is no such active key."""
        ...

    async def insert_requests(self, records: list[RequestRecord]) -> None: ...

    async def spend_by_key(self, day: date) -> dict[str, float]: ...

    async def usage_summary(
        self, day: date, key_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Billed requests per provider and model: every request a provider answered,
        including streams cut short, but not cache hits or failed requests."""
        ...

    async def tasks_summary(
        self, day: date, key_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Requests, billed tokens, cost and latency per task tag, for one day."""
        ...

    async def sessions_summary(
        self, day: date, key_ids: list[str] | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """The same per session (a run, a conversation), newest first."""
        ...

    async def session_detail(self, session: str) -> dict[str, Any] | None:
        """One session across all days: totals, and the same per task and per model."""
        ...

    async def insert_samples(self, samples: list[Sample]) -> None: ...

    async def list_samples(
        self, key_id: str | None, task: str | None, limit: int
    ) -> list[dict[str, Any]]: ...

    async def delete_samples(self, key_id: str, actor: str) -> int:
        """Delete a key's samples and write the audit entry together. Returns how many."""
        ...

    async def purge_samples(self, older_than: datetime) -> int: ...

    async def append_audit(
        self, actor: str, action: str, target: str, detail: dict[str, Any]
    ) -> None: ...

    async def list_audit(self, limit: int) -> list[dict[str, Any]]: ...

    async def create_batch(self, record: BatchRecord) -> None: ...

    async def get_batch(self, batch_id: str) -> BatchRecord | None: ...

    async def find_batch(self, key_id: str, idempotency_key: str) -> BatchRecord | None:
        """The key's batch sent under this idempotency key, if there is one."""
        ...

    async def open_batches(self) -> list[BatchRecord]:
        """Every batch whose results are not yet counted, oldest first."""
        ...

    async def open_batch_estimates(self) -> dict[str, float]:
        """The estimated cost of every batch not yet counted, per key."""
        ...

    async def account_batch(self, batch_id: str, cost_usd: float, at: datetime) -> bool:
        """Mark an open batch counted. True only for the one call that did it, so a batch's
        results reach the ledger once however many replicas read them."""
        ...

    async def mark_batch_deleted(self, batch_id: str) -> None: ...

    async def heartbeat(self, replica_id: str) -> None: ...

    async def live_replicas(self, within_seconds: float) -> int: ...
