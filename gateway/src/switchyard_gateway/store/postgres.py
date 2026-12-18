"""The PostgreSQL store, used whenever SWITCHYARD_DATABASE_URL is set."""

from __future__ import annotations

import json
from datetime import date
from importlib import resources
from typing import Any

import asyncpg

from ..records import KeyRecord, RequestRecord
from .base import StoreUnavailable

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
    "sensitive, redact, created_at, revoked_at"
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
)

_INSERT_AUDIT = (
    "INSERT INTO audit_log (actor, action, target, detail) VALUES ($1, $2, $3, $4::jsonb)"
)

_INSERT_REQUEST = (
    f"INSERT INTO requests ({', '.join(_REQUEST_COLUMNS)}) VALUES ("  # noqa: S608
    + ", ".join(f"${i}" for i in range(1, len(_REQUEST_COLUMNS) + 1))
    + ") ON CONFLICT (request_id) DO NOTHING"
)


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
        created_at=row["created_at"],
        revoked_at=row["revoked_at"],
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
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)",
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
