"""An in-process store for local runs and tests. Nothing survives a restart."""

from __future__ import annotations

import asyncio
import dataclasses
from collections import defaultdict
from datetime import date
from typing import Any

from ..records import KeyRecord, RequestRecord, utcnow
from .base import StoreUnavailable


class MemoryStore:
    def __init__(self) -> None:
        self.keys: dict[str, KeyRecord] = {}
        self.requests: dict[str, RequestRecord] = {}
        self.audit: list[dict[str, Any]] = []
        self.replicas: dict[str, float] = {}
        self.failing = False
        self._lock = asyncio.Lock()

    def _check(self) -> None:
        if self.failing:
            raise StoreUnavailable("memory store is set to fail")

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def get_key(self, key_id: str) -> KeyRecord | None:
        self._check()
        record = self.keys.get(key_id)
        return dataclasses.replace(record) if record else None

    async def active_keys(self) -> list[KeyRecord]:
        self._check()
        return [dataclasses.replace(k) for k in self.keys.values() if k.active]

    async def list_keys(self) -> list[KeyRecord]:
        self._check()
        return [dataclasses.replace(k) for k in self.keys.values()]

    async def create_key(self, record: KeyRecord, actor: str) -> None:
        self._check()
        async with self._lock:
            if record.key_id in self.keys:
                raise ValueError(f"key {record.key_id} already exists")
            self.keys[record.key_id] = dataclasses.replace(record)
            self._audit(actor, "key.create", record.key_id, record.public_view())

    async def revoke_key(self, key_id: str, actor: str) -> bool:
        self._check()
        async with self._lock:
            record = self.keys.get(key_id)
            if record is None or record.revoked_at is not None:
                return False
            record.revoked_at = utcnow()
            self._audit(actor, "key.revoke", key_id, {})
            return True

    async def insert_requests(self, records: list[RequestRecord]) -> None:
        self._check()
        async with self._lock:
            for record in records:
                self.requests.setdefault(record.request_id, record)

    async def spend_by_key(self, day: date) -> dict[str, float]:
        self._check()
        totals: dict[str, float] = defaultdict(float)
        for record in self.requests.values():
            if record.day == day:
                totals[record.key_id] += record.cost_usd
        return dict(totals)

    async def usage_summary(
        self, day: date, key_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        self._check()
        rows: dict[tuple[str, str], dict[str, Any]] = {}
        for record in self.requests.values():
            if record.day != day or record.outcome == "error" or record.cache_hit:
                continue
            if key_ids is not None and record.key_id not in key_ids:
                continue
            row = rows.setdefault(
                (record.provider, record.model),
                {
                    "provider": record.provider,
                    "model": record.model,
                    "requests": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": 0.0,
                },
            )
            row["requests"] += 1
            row["input_tokens"] += record.input_tokens
            row["output_tokens"] += record.output_tokens
            row["cost_usd"] += record.cost_usd
        return [rows[k] for k in sorted(rows)]

    async def append_audit(
        self, actor: str, action: str, target: str, detail: dict[str, Any]
    ) -> None:
        self._check()
        self._audit(actor, action, target, detail)

    def _audit(self, actor: str, action: str, target: str, detail: dict[str, Any]) -> None:
        self.audit.append(
            {
                "id": len(self.audit) + 1,
                "at": utcnow().isoformat(),
                "actor": actor,
                "action": action,
                "target": target,
                "detail": dict(detail),
            }
        )

    async def list_audit(self, limit: int) -> list[dict[str, Any]]:
        self._check()
        return list(reversed(self.audit))[:limit]

    async def heartbeat(self, replica_id: str) -> None:
        self._check()
        self.replicas[replica_id] = utcnow().timestamp()

    async def live_replicas(self, within_seconds: float) -> int:
        self._check()
        cutoff = utcnow().timestamp() - within_seconds
        return sum(1 for seen in self.replicas.values() if seen >= cutoff)
