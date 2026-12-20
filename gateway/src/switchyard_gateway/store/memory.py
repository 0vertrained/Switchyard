"""An in-process store for local runs and tests. Nothing survives a restart."""

from __future__ import annotations

import asyncio
import dataclasses
from collections import defaultdict
from datetime import date, datetime
from typing import Any

from ..records import BatchRecord, KeyRecord, RequestRecord, Sample, utcnow
from .base import KEY_CHANGES, StoreUnavailable


class MemoryStore:
    def __init__(self) -> None:
        self.keys: dict[str, KeyRecord] = {}
        self.requests: dict[str, RequestRecord] = {}
        self.samples: dict[str, Sample] = {}
        self.audit: list[dict[str, Any]] = []
        self.replicas: dict[str, float] = {}
        self.batches: dict[str, BatchRecord] = {}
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

    async def update_key(
        self, key_id: str, changes: dict[str, Any], actor: str
    ) -> KeyRecord | None:
        self._check()
        unknown = set(changes) - KEY_CHANGES
        if unknown:
            raise ValueError(f"these key fields cannot change: {sorted(unknown)}")
        async with self._lock:
            record = self.keys.get(key_id)
            if record is None or record.revoked_at is not None:
                return None
            for name, value in changes.items():
                setattr(record, name, value)
            if changes:
                self._audit(actor, "key.update", key_id, dict(changes))
            return dataclasses.replace(record)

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

    async def tasks_summary(
        self, day: date, key_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        self._check()
        groups: dict[str, list[RequestRecord]] = defaultdict(list)
        for record in self.requests.values():
            if record.day == day and (key_ids is None or record.key_id in key_ids):
                groups[record.task].append(record)
        rows = [{"task": task, **_summarize(records)} for task, records in groups.items()]
        return sorted(rows, key=lambda row: (-row["cost_usd"], row["task"]))

    async def sessions_summary(
        self, day: date, key_ids: list[str] | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        self._check()
        groups: dict[str, list[RequestRecord]] = defaultdict(list)
        for record in self.requests.values():
            if (
                record.day == day
                and record.session
                and (key_ids is None or record.key_id in key_ids)
            ):
                groups[record.session].append(record)
        rows = [
            {"session": session, **_span(records), **_summarize(records)}
            for session, records in groups.items()
        ]
        return sorted(rows, key=lambda row: row["last_at"], reverse=True)[:limit]

    async def session_detail(self, session: str) -> dict[str, Any] | None:
        self._check()
        records = [r for r in self.requests.values() if r.session == session]
        if not records:
            return None
        by_task: dict[str, list[RequestRecord]] = defaultdict(list)
        by_model: dict[tuple[str, str], list[RequestRecord]] = defaultdict(list)
        for record in records:
            by_task[record.task].append(record)
            by_model[(record.provider, record.model)].append(record)
        return {
            "session": session,
            "totals": {**_span(records), **_summarize(records)},
            "by_task": [{"task": t, **_summarize(rs)} for t, rs in sorted(by_task.items())],
            "by_model": [
                {"provider": p, "model": m, **_summarize(rs)}
                for (p, m), rs in sorted(by_model.items())
            ],
        }

    async def insert_samples(self, samples: list[Sample]) -> None:
        self._check()
        for sample in samples:
            self.samples.setdefault(sample.request_id, sample)

    async def list_samples(
        self, key_id: str | None, task: str | None, limit: int
    ) -> list[dict[str, Any]]:
        self._check()
        found = [
            s
            for s in self.samples.values()
            if (key_id is None or s.key_id == key_id) and (task is None or s.task == task)
        ]
        found.sort(key=lambda s: s.ts, reverse=True)
        return [{**dataclasses.asdict(s), "ts": s.ts.isoformat()} for s in found[:limit]]

    async def delete_samples(self, key_id: str, actor: str) -> int:
        self._check()
        doomed = [rid for rid, s in self.samples.items() if s.key_id == key_id]
        for rid in doomed:
            del self.samples[rid]
        self._audit(actor, "samples.delete", key_id, {"deleted": len(doomed)})
        return len(doomed)

    async def purge_samples(self, older_than: datetime) -> int:
        self._check()
        doomed = [rid for rid, s in self.samples.items() if s.ts < older_than]
        for rid in doomed:
            del self.samples[rid]
        return len(doomed)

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

    async def create_batch(self, record: BatchRecord) -> None:
        self._check()
        async with self._lock:
            if record.batch_id in self.batches:
                raise ValueError(f"batch {record.batch_id} already exists")
            if record.idempotency_key and any(
                (b.key_id, b.idempotency_key) == (record.key_id, record.idempotency_key)
                for b in self.batches.values()
            ):
                raise ValueError("a batch with this idempotency key already exists")
            self.batches[record.batch_id] = dataclasses.replace(record, items=list(record.items))

    async def get_batch(self, batch_id: str) -> BatchRecord | None:
        self._check()
        record = self.batches.get(batch_id)
        return dataclasses.replace(record, items=list(record.items)) if record else None

    async def find_batch(self, key_id: str, idempotency_key: str) -> BatchRecord | None:
        self._check()
        for record in self.batches.values():
            if idempotency_key and (record.key_id, record.idempotency_key) == (
                key_id,
                idempotency_key,
            ):
                return dataclasses.replace(record, items=list(record.items))
        return None

    async def open_batches(self) -> list[BatchRecord]:
        self._check()
        found = [r for r in self.batches.values() if r.status == "open"]
        return [
            dataclasses.replace(r, items=list(r.items)) for r in sorted(found, key=lambda r: r.ts)
        ]

    async def open_batch_estimates(self) -> dict[str, float]:
        self._check()
        totals: dict[str, float] = defaultdict(float)
        for record in self.batches.values():
            if record.status == "open":
                totals[record.key_id] += record.estimate_usd
        return dict(totals)

    async def account_batch(self, batch_id: str, cost_usd: float, at: datetime) -> bool:
        self._check()
        async with self._lock:
            record = self.batches.get(batch_id)
            if record is None or record.status != "open":
                return False
            record.status = "accounted"
            record.cost_usd = cost_usd
            record.accounted_at = at
            return True

    async def mark_batch_deleted(self, batch_id: str) -> None:
        self._check()
        record = self.batches.get(batch_id)
        if record is not None:
            record.deleted = True

    async def heartbeat(self, replica_id: str) -> None:
        self._check()
        self.replicas[replica_id] = utcnow().timestamp()

    async def live_replicas(self, within_seconds: float) -> int:
        self._check()
        cutoff = utcnow().timestamp() - within_seconds
        return sum(1 for seen in self.replicas.values() if seen >= cutoff)


def _percentile(values: list[float], q: float) -> float | None:
    """Linear interpolation between closest ranks, as PostgreSQL's percentile_cont does."""
    if not values:
        return None
    ordered = sorted(values)
    position = q * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    value = ordered[low] + (ordered[high] - ordered[low]) * (position - low)
    return round(value, 1)


def _summarize(records: list[RequestRecord]) -> dict[str, Any]:
    billed = [r for r in records if not r.cache_hit]
    ok = [r.latency_ms for r in records if r.outcome == "ok"]
    return {
        "requests": len(records),
        "errors": sum(1 for r in records if r.outcome == "error"),
        "cache_hits": sum(1 for r in records if r.cache_hit),
        "fell_back": sum(1 for r in records if r.fallbacks > 0),
        "input_tokens": sum(r.input_tokens for r in billed),
        "output_tokens": sum(r.output_tokens for r in billed),
        "cost_usd": sum(r.cost_usd for r in records),
        "p50_latency_ms": _percentile(ok, 0.5),
        "p95_latency_ms": _percentile(ok, 0.95),
    }


def _span(records: list[RequestRecord]) -> dict[str, Any]:
    return {
        "first_at": min(r.ts for r in records).isoformat(),
        "last_at": max(r.ts for r in records).isoformat(),
    }
