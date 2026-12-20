"""The PostgreSQL store, used whenever SWITCHYARD_DATABASE_URL is set."""

from __future__ import annotations

import json
from datetime import date, datetime
from importlib import resources
from typing import Any

import asyncpg

from ..records import BatchRecord, KeyRecord, RequestRecord, Sample
from .base import KEY_CHANGES, StoreUnavailable

_MIGRATION_LOCK = 0x5357_4954  # "SWIT": one lock id for schema changes across replicas

# Errors that mean "the database is unreachable or overloaded", as opposed to a bad query.
_UNAVAILABLE = (
    OSError,
    TimeoutError,
    asyncpg.PostgresConnectionError,
    asyncpg.InterfaceError,
    asyncpg.CannotConnectNowError,
    asyncpg.TooManyConnectionsError,
)

_KEY_COLUMNS = (
    "key_id, name, team, salt, secret_hash, allowed_models, rpm, daily_budget_usd, "
    "sensitive, redact, sample_rate, created_at, revoked_at"
)

_REQUEST_COLUMNS = (
    "request_id",
    "ts",
    "day",
    "key_id",
    "team",
    "task",
    "route",
    "provider",
    "model",
    "status",
    "outcome",
    "stream",
    "input_tokens",
    "output_tokens",
    "usage_estimated",
    "cost_usd",
    "latency_ms",
    "ttft_ms",
    "upstream_ms",
    "overhead_ms",
    "cache_hit",
    "fallbacks",
    "policy_version",
    "prompt_hash",
    "error_type",
    "replica_id",
    "session",
    "batch_id",
)

_INSERT_AUDIT = (
    "INSERT INTO audit_log (actor, action, target, detail) VALUES ($1, $2, $3, $4::jsonb)"
)

_INSERT_REQUEST = (
    f"INSERT INTO requests ({', '.join(_REQUEST_COLUMNS)}) VALUES ("  # noqa: S608
    + ", ".join(f"${i}" for i in range(1, len(_REQUEST_COLUMNS) + 1))
    + ") ON CONFLICT (request_id) DO NOTHING"
)


# What every summary row counts. Tokens and cost are what providers billed, so cache hits
# are left out of them; requests counts everything that was admitted.
_SUMMARY_COLUMNS = (
    "count(*) AS requests, "
    "count(*) FILTER (WHERE outcome = 'error') AS errors, "
    "count(*) FILTER (WHERE cache_hit) AS cache_hits, "
    "count(*) FILTER (WHERE fallbacks > 0) AS fell_back, "
    "coalesce(sum(input_tokens) FILTER (WHERE NOT cache_hit), 0)::bigint AS input_tokens, "
    "coalesce(sum(output_tokens) FILTER (WHERE NOT cache_hit), 0)::bigint AS output_tokens, "
    "coalesce(sum(cost_usd), 0)::float8 AS cost_usd, "
    "percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) "
    "FILTER (WHERE outcome = 'ok') AS p50_latency_ms, "
    "percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) "
    "FILTER (WHERE outcome = 'ok') AS p95_latency_ms"
)

_SAMPLE_COLUMNS = (
    "request_id",
    "ts",
    "key_id",
    "team",
    "task",
    "session",
    "route",
    "provider",
    "model",
    "outcome",
    "messages",
    "response",
    "redactions",
    "truncated",
)

_INSERT_SAMPLE = (
    f"INSERT INTO samples ({', '.join(_SAMPLE_COLUMNS)}) VALUES ("  # noqa: S608
    + ", ".join(f"${i}" for i in range(1, len(_SAMPLE_COLUMNS) + 1))
    + ") ON CONFLICT (request_id) DO NOTHING"
)


def _summary(row: asyncpg.Record) -> dict[str, Any]:
    out = dict(row)
    for name in ("first_at", "last_at"):
        if out.get(name) is not None:
            out[name] = out[name].isoformat()
    for name in ("p50_latency_ms", "p95_latency_ms"):
        if out.get(name) is not None:
            out[name] = round(float(out[name]), 1)
    return out


def _key_from_row(row: asyncpg.Record) -> KeyRecord:
    budget = row["daily_budget_usd"]
    return KeyRecord(
        key_id=row["key_id"],
        name=row["name"],
        team=row["team"],
        salt=row["salt"],
        secret_hash=row["secret_hash"],
        allowed_models=list(row["allowed_models"]),
        rpm=row["rpm"],
        daily_budget_usd=float(budget) if budget is not None else None,
        sensitive=row["sensitive"],
        redact=row["redact"],
        sample_rate=float(row["sample_rate"]),
        created_at=row["created_at"],
        revoked_at=row["revoked_at"],
    )


_BATCH_COLUMNS = (
    "batch_id, ts, key_id, team, task, session, route, provider, model, provider_batch_id, "
    "idempotency_key, items, estimate_usd, status, cost_usd, accounted_at, deleted"
)


def _batch_from_row(row: asyncpg.Record) -> BatchRecord:
    return BatchRecord(
        batch_id=row["batch_id"],
        ts=row["ts"],
        key_id=row["key_id"],
        team=row["team"],
        task=row["task"],
        session=row["session"],
        route=row["route"],
        provider=row["provider"],
        model=row["model"],
        provider_batch_id=row["provider_batch_id"],
        idempotency_key=row["idempotency_key"],
        items=json.loads(row["items"]),
        estimate_usd=float(row["estimate_usd"]),
        status=row["status"],
        cost_usd=float(row["cost_usd"]),
        accounted_at=row["accounted_at"],
        deleted=row["deleted"],
    )


class PostgresStore:
    def __init__(self, dsn: str, min_size: int = 1, max_size: int = 10):
        self._dsn = dsn
        self._min = min_size
        self._max = max_size
        self._pool: asyncpg.Pool | None = None

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise StoreUnavailable("store not started")
        return self._pool

    async def start(self) -> None:
        if self._pool is None:
            self._pool = await asyncpg.create_pool(
                self._dsn, min_size=self._min, max_size=self._max, command_timeout=5
            )
        schema = resources.files(__package__).joinpath("schema.sql").read_text()
        async with self._pool.acquire() as conn:
            await conn.execute("SELECT pg_advisory_lock($1)", _MIGRATION_LOCK)
            try:
                await conn.execute(schema)
            finally:
                await conn.execute("SELECT pg_advisory_unlock($1)", _MIGRATION_LOCK)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def _fetch(self, query: str, *args: Any) -> list[asyncpg.Record]:
        try:
            return await self.pool.fetch(query, *args)
        except _UNAVAILABLE as exc:
            raise StoreUnavailable(str(exc)) from exc

    async def _execute(self, query: str, *args: Any) -> str:
        try:
            return await self.pool.execute(query, *args)
        except _UNAVAILABLE as exc:
            raise StoreUnavailable(str(exc)) from exc

    async def get_key(self, key_id: str) -> KeyRecord | None:
        rows = await self._fetch(
            f"SELECT {_KEY_COLUMNS} FROM api_keys WHERE key_id = $1",  # noqa: S608
            key_id,
        )
        return _key_from_row(rows[0]) if rows else None

    async def active_keys(self) -> list[KeyRecord]:
        rows = await self._fetch(
            f"SELECT {_KEY_COLUMNS} FROM api_keys WHERE revoked_at IS NULL"  # noqa: S608
        )
        return [_key_from_row(r) for r in rows]

    async def list_keys(self) -> list[KeyRecord]:
        rows = await self._fetch(
            f"SELECT {_KEY_COLUMNS} FROM api_keys ORDER BY created_at"  # noqa: S608
        )
        return [_key_from_row(r) for r in rows]

    async def create_key(self, record: KeyRecord, actor: str) -> None:
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    f"INSERT INTO api_keys ({_KEY_COLUMNS}) "  # noqa: S608
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)",
                    record.key_id,
                    record.name,
                    record.team,
                    record.salt,
                    record.secret_hash,
                    record.allowed_models,
                    record.rpm,
                    record.daily_budget_usd,
                    record.sensitive,
                    record.redact,
                    record.sample_rate,
                    record.created_at,
                    record.revoked_at,
                )
                await conn.execute(
                    _INSERT_AUDIT,
                    actor,
                    "key.create",
                    record.key_id,
                    json.dumps(record.public_view()),
                )
        except _UNAVAILABLE as exc:
            raise StoreUnavailable(str(exc)) from exc

    async def revoke_key(self, key_id: str, actor: str) -> bool:
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                revoked = await conn.fetchval(
                    "UPDATE api_keys SET revoked_at = now() "
                    "WHERE key_id = $1 AND revoked_at IS NULL RETURNING key_id",
                    key_id,
                )
                if revoked is None:
                    return False
                await conn.execute(_INSERT_AUDIT, actor, "key.revoke", key_id, "{}")
                return True
        except _UNAVAILABLE as exc:
            raise StoreUnavailable(str(exc)) from exc

    async def update_key(
        self, key_id: str, changes: dict[str, Any], actor: str
    ) -> KeyRecord | None:
        unknown = set(changes) - KEY_CHANGES
        if unknown:
            raise ValueError(f"these key fields cannot change: {sorted(unknown)}")
        if not changes:
            return await self.get_key(key_id)
        names = sorted(changes)
        assignments = ", ".join(f"{name} = ${i}" for i, name in enumerate(names, start=2))
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                row = await conn.fetchrow(
                    f"UPDATE api_keys SET {assignments} "  # noqa: S608 - names come from KEY_CHANGES
                    f"WHERE key_id = $1 AND revoked_at IS NULL RETURNING {_KEY_COLUMNS}",
                    key_id,
                    *(changes[name] for name in names),
                )
                if row is None:
                    return None
                await conn.execute(_INSERT_AUDIT, actor, "key.update", key_id, json.dumps(changes))
                return _key_from_row(row)
        except _UNAVAILABLE as exc:
            raise StoreUnavailable(str(exc)) from exc

    async def insert_requests(self, records: list[RequestRecord]) -> None:
        if not records:
            return
        rows = [
            (
                r.request_id,
                r.ts,
                r.day,
                r.key_id,
                r.team,
                r.task,
                r.route,
                r.provider,
                r.model,
                r.status,
                r.outcome,
                r.stream,
                r.input_tokens,
                r.output_tokens,
                r.usage_estimated,
                r.cost_usd,
                r.latency_ms,
                r.ttft_ms,
                r.upstream_ms,
                r.overhead_ms,
                r.cache_hit,
                r.fallbacks,
                r.policy_version,
                r.prompt_hash,
                r.error_type,
                r.replica_id,
                r.session,
                r.batch_id,
            )
            for r in records
        ]
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                await conn.executemany(_INSERT_REQUEST, rows)
        except _UNAVAILABLE as exc:
            raise StoreUnavailable(str(exc)) from exc

    async def spend_by_key(self, day: date) -> dict[str, float]:
        rows = await self._fetch(
            "SELECT key_id, sum(cost_usd)::float8 AS spent FROM requests "
            "WHERE day = $1 GROUP BY key_id",
            day,
        )
        return {r["key_id"]: r["spent"] for r in rows}

    async def usage_summary(
        self, day: date, key_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        rows = await self._fetch(
            "SELECT provider, model, count(*) AS requests, "
            "sum(input_tokens)::bigint AS input_tokens, "
            "sum(output_tokens)::bigint AS output_tokens, "
            "sum(cost_usd)::float8 AS cost_usd "
            "FROM requests WHERE day = $1 AND outcome <> 'error' AND NOT cache_hit "
            "AND ($2::text[] IS NULL OR key_id = ANY($2::text[])) "
            "GROUP BY provider, model ORDER BY provider, model",
            day,
            key_ids,
        )
        return [dict(r) for r in rows]

    async def tasks_summary(
        self, day: date, key_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        rows = await self._fetch(
            f"SELECT task, {_SUMMARY_COLUMNS} FROM requests "  # noqa: S608
            "WHERE day = $1 AND ($2::text[] IS NULL OR key_id = ANY($2::text[])) "
            "GROUP BY task ORDER BY cost_usd DESC, task",
            day,
            key_ids,
        )
        return [_summary(r) for r in rows]

    async def sessions_summary(
        self, day: date, key_ids: list[str] | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        rows = await self._fetch(
            f"SELECT session, min(ts) AS first_at, max(ts) AS last_at, {_SUMMARY_COLUMNS} "  # noqa: S608
            "FROM requests WHERE day = $1 AND session <> '' "
            "AND ($2::text[] IS NULL OR key_id = ANY($2::text[])) "
            "GROUP BY session ORDER BY max(ts) DESC LIMIT $3",
            day,
            key_ids,
            limit,
        )
        return [_summary(r) for r in rows]

    async def session_detail(self, session: str) -> dict[str, Any] | None:
        totals = await self._fetch(
            f"SELECT min(ts) AS first_at, max(ts) AS last_at, {_SUMMARY_COLUMNS} "  # noqa: S608
            "FROM requests WHERE session = $1",
            session,
        )
        if not totals or totals[0]["requests"] == 0:
            return None
        by_task = await self._fetch(
            f"SELECT task, {_SUMMARY_COLUMNS} FROM requests WHERE session = $1 "  # noqa: S608
            "GROUP BY task ORDER BY task",
            session,
        )
        by_model = await self._fetch(
            f"SELECT provider, model, {_SUMMARY_COLUMNS} FROM requests "  # noqa: S608
            "WHERE session = $1 GROUP BY provider, model ORDER BY provider, model",
            session,
        )
        return {
            "session": session,
            "totals": _summary(totals[0]),
            "by_task": [_summary(r) for r in by_task],
            "by_model": [_summary(r) for r in by_model],
        }

    async def insert_samples(self, samples: list[Sample]) -> None:
        if not samples:
            return
        rows = [
            (
                x.request_id,
                x.ts,
                x.key_id,
                x.team,
                x.task,
                x.session,
                x.route,
                x.provider,
                x.model,
                x.outcome,
                x.messages,
                x.response,
                x.redactions,
                x.truncated,
            )
            for x in samples
        ]
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                await conn.executemany(_INSERT_SAMPLE, rows)
        except _UNAVAILABLE as exc:
            raise StoreUnavailable(str(exc)) from exc

    async def list_samples(
        self, key_id: str | None, task: str | None, limit: int
    ) -> list[dict[str, Any]]:
        rows = await self._fetch(
            f"SELECT {', '.join(_SAMPLE_COLUMNS)} FROM samples "  # noqa: S608
            "WHERE ($1::text IS NULL OR key_id = $1) AND ($2::text IS NULL OR task = $2) "
            "ORDER BY ts DESC LIMIT $3",
            key_id,
            task,
            limit,
        )
        return [{**dict(r), "ts": r["ts"].isoformat()} for r in rows]

    async def delete_samples(self, key_id: str, actor: str) -> int:
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                status = await conn.execute("DELETE FROM samples WHERE key_id = $1", key_id)
                deleted = int(status.split()[-1])
                await conn.execute(
                    _INSERT_AUDIT, actor, "samples.delete", key_id, json.dumps({"deleted": deleted})
                )
                return deleted
        except _UNAVAILABLE as exc:
            raise StoreUnavailable(str(exc)) from exc

    async def purge_samples(self, older_than: datetime) -> int:
        status = await self._execute("DELETE FROM samples WHERE ts < $1", older_than)
        return int(status.split()[-1])

    async def append_audit(
        self, actor: str, action: str, target: str, detail: dict[str, Any]
    ) -> None:
        await self._execute(_INSERT_AUDIT, actor, action, target, json.dumps(detail))

    async def list_audit(self, limit: int) -> list[dict[str, Any]]:
        rows = await self._fetch(
            "SELECT id, at, actor, action, target, detail FROM audit_log ORDER BY id DESC LIMIT $1",
            limit,
        )
        return [
            {
                "id": r["id"],
                "at": r["at"].isoformat(),
                "actor": r["actor"],
                "action": r["action"],
                "target": r["target"],
                "detail": json.loads(r["detail"]),
            }
            for r in rows
        ]

    async def create_batch(self, record: BatchRecord) -> None:
        await self._execute(
            f"INSERT INTO batches ({_BATCH_COLUMNS}) "  # noqa: S608
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb, "
            "$13, $14, $15, $16, $17)",
            record.batch_id,
            record.ts,
            record.key_id,
            record.team,
            record.task,
            record.session,
            record.route,
            record.provider,
            record.model,
            record.provider_batch_id,
            record.idempotency_key,
            json.dumps(record.items),
            record.estimate_usd,
            record.status,
            record.cost_usd,
            record.accounted_at,
            record.deleted,
        )

    async def get_batch(self, batch_id: str) -> BatchRecord | None:
        rows = await self._fetch(
            f"SELECT {_BATCH_COLUMNS} FROM batches WHERE batch_id = $1",  # noqa: S608
            batch_id,
        )
        return _batch_from_row(rows[0]) if rows else None

    async def find_batch(self, key_id: str, idempotency_key: str) -> BatchRecord | None:
        rows = await self._fetch(
            f"SELECT {_BATCH_COLUMNS} FROM batches "  # noqa: S608
            "WHERE key_id = $1 AND idempotency_key = $2 AND idempotency_key <> ''",
            key_id,
            idempotency_key,
        )
        return _batch_from_row(rows[0]) if rows else None

    async def open_batches(self) -> list[BatchRecord]:
        rows = await self._fetch(
            f"SELECT {_BATCH_COLUMNS} FROM batches WHERE status = 'open' ORDER BY ts"  # noqa: S608
        )
        return [_batch_from_row(r) for r in rows]

    async def open_batch_estimates(self) -> dict[str, float]:
        rows = await self._fetch(
            "SELECT key_id, sum(estimate_usd)::float8 AS estimate FROM batches "
            "WHERE status = 'open' GROUP BY key_id"
        )
        return {r["key_id"]: r["estimate"] for r in rows}

    async def account_batch(self, batch_id: str, cost_usd: float, at: datetime) -> bool:
        rows = await self._fetch(
            "UPDATE batches SET status = 'accounted', cost_usd = $2, accounted_at = $3 "
            "WHERE batch_id = $1 AND status = 'open' RETURNING batch_id",
            batch_id,
            cost_usd,
            at,
        )
        return bool(rows)

    async def mark_batch_deleted(self, batch_id: str) -> None:
        await self._execute("UPDATE batches SET deleted = true WHERE batch_id = $1", batch_id)

    async def heartbeat(self, replica_id: str) -> None:
        await self._execute(
            "INSERT INTO replicas (replica_id, last_seen) VALUES ($1, now()) "
            "ON CONFLICT (replica_id) DO UPDATE SET last_seen = excluded.last_seen",
            replica_id,
        )

    async def live_replicas(self, within_seconds: float) -> int:
        rows = await self._fetch(
            "SELECT count(*) AS n FROM replicas "
            "WHERE last_seen > now() - make_interval(secs => $1)",
            within_seconds,
        )
        return int(rows[0]["n"])
