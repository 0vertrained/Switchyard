"""Where keys, the request ledger, the audit log and replica heartbeats live."""

from .base import Store, StoreUnavailable
from .memory import MemoryStore

__all__ = ["MemoryStore", "Store", "StoreUnavailable", "open_store"]


def open_store(database_url: str | None) -> Store:
    if not database_url:
        return MemoryStore()
    from .postgres import PostgresStore

    return PostgresStore(database_url)
