"""The storage interface the gateway depends on."""

from __future__ import annotations

from datetime import date
from typing import Any, Protocol

from ..records import KeyRecord, RequestRecord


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

    async def insert_requests(self, records: list[RequestRecord]) -> None: ...

    async def spend_by_key(self, day: date) -> dict[str, float]: ...

    async def usage_summary(
        self, day: date, key_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Billed requests per provider and model: every request a provider answered,
        including streams cut short, but not cache hits or failed requests."""
        ...

    async def append_audit(
        self, actor: str, action: str, target: str, detail: dict[str, Any]
    ) -> None: ...

    async def list_audit(self, limit: int) -> list[dict[str, Any]]: ...

    async def heartbeat(self, replica_id: str) -> None: ...

    async def live_replicas(self, within_seconds: float) -> int: ...
