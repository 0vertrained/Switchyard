"""The PostgreSQL store. Runs only when SWITCHYARD_TEST_DATABASE_URL points at a database
it may wipe, as in CI: `make test-db` starts one in Docker."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import asyncpg
import pytest
from switchyard_gateway import keys as keylib
from switchyard_gateway.records import RequestRecord, utcnow
from switchyard_gateway.store.postgres import PostgresStore

from .conftest import ADMIN, running_env

DSN = os.environ.get("SWITCHYARD_TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not DSN, reason="set SWITCHYARD_TEST_DATABASE_URL to run"),
]


async def _wipe() -> None:
    conn = await asyncpg.connect(DSN)
    try:
        await conn.execute(
            "DROP TABLE IF EXISTS api_keys, requests, audit_log, replicas CASCADE;"
            "DROP FUNCTION IF EXISTS audit_log_is_append_only() CASCADE;"
        )
    finally:
        await conn.close()


@pytest.fixture
async def store() -> AsyncIterator[PostgresStore]:
    assert DSN is not None
    await _wipe()
    pg = PostgresStore(DSN)
    await pg.start()
    yield pg
    await pg.close()


def _record(request_id: str, key_id: str, cost: float, **changes: object) -> RequestRecord:
    record = RequestRecord(
        request_id=request_id,
        ts=utcnow(),
        key_id=key_id,
        team="tests",
        task="untagged",
        route="default",
        provider="fake-a",
        model="fake-small",
        status=200,
        outcome="ok",
        stream=False,
        input_tokens=10,
        output_tokens=20,
        cost_usd=cost,
        latency_ms=12.5,
        policy_version="static-test",
        prompt_hash="abc",
        replica_id="r1",
    )
    return replace(record, **changes)  # type: ignore[arg-type]


async def test_schema_can_be_applied_again(store: PostgresStore) -> None:
    assert DSN is not None
    second = PostgresStore(DSN)
    await second.start()
    await second.close()


async def test_keys_round_trip(store: PostgresStore) -> None:
    record, plaintext = keylib.new_key(
        name="ensemble", team="agents", allowed_models=["default"], daily_budget_usd=2.5
    )
    await store.create_key(record, "test")
    loaded = await store.get_key(record.key_id)
    assert loaded is not None
    assert loaded.allowed_models == ["default"] and loaded.daily_budget_usd == 2.5
    _, secret = keylib.parse(plaintext)  # type: ignore[misc]
    assert keylib.verify(loaded, secret)
    assert [k.key_id for k in await store.active_keys()] == [record.key_id]
    assert await store.revoke_key(record.key_id, "test")
    assert not await store.revoke_key(record.key_id, "test")
    actions = [entry["action"] for entry in await store.list_audit(10)]
    assert actions == ["key.revoke", "key.create"], "each change wrote its audit entry"
    assert await store.active_keys() == []
    assert (await store.get_key(record.key_id)).revoked_at is not None  # type: ignore[union-attr]


async def test_requests_are_written_once_and_summed(store: PostgresStore) -> None:
    batch = [
        _record("r1", "k1", 0.25),
        _record("r2", "k1", 0.50),
        _record("r3", "k2", 1.00),
        _record("r4", "k2", 0.0, cache_hit=True),
        _record("r5", "k2", 0.0, outcome="error", status=502),
        _record("r6", "k1", 0.10, outcome="stream_error"),
    ]
    await store.insert_requests(batch)
    await store.insert_requests(batch[:2])  # a retried batch must not double count
    today = utcnow().date()
    spend = await store.spend_by_key(today)
    assert spend == pytest.approx({"k1": 0.85, "k2": 1.0})
    (row,) = await store.usage_summary(today)
    assert row["requests"] == 4, "cut-short streams are billed; cache hits and errors are not"
    assert (row["input_tokens"], row["output_tokens"]) == (40, 80)
    (only_k1,) = await store.usage_summary(today, ["k1"])
    assert only_k1["requests"] == 3
    yesterday = today - timedelta(days=1)
    assert await store.spend_by_key(yesterday) == {}


async def test_audit_log_is_append_only(store: PostgresStore) -> None:
    await store.append_audit("admin", "key.create", "k1", {"name": "x"})
    (entry,) = await store.list_audit(10)
    assert entry["action"] == "key.create" and entry["detail"] == {"name": "x"}
    for statement in (
        "UPDATE audit_log SET actor = 'someone-else'",
        "DELETE FROM audit_log",
        "TRUNCATE audit_log",
    ):
        with pytest.raises(asyncpg.RaiseError, match="append-only"):
            await store.pool.execute(statement)
    assert len(await store.list_audit(10)) == 1


async def test_replica_heartbeats(store: PostgresStore) -> None:
    await store.heartbeat("replica-1")
    await store.heartbeat("replica-2")
    await store.heartbeat("replica-1")
    assert await store.live_replicas(15) == 2
    await store.pool.execute(
        "UPDATE replicas SET last_seen = now() - interval '1 minute' WHERE replica_id = $1",
        "replica-2",
    )
    assert await store.live_replicas(15) == 1


async def test_gateway_on_postgres(tmp_path: Path) -> None:
    assert DSN is not None
    await _wipe()
    async with running_env(tmp_path, store=PostgresStore(DSN)) as env:
        key = await env.new_key(daily_budget_usd=1)
        for _ in range(3):
            assert (await env.chat(key)).status_code == 200
        await env.flush()
        summary = (await env.client.get("/admin/ledger/summary", headers=ADMIN)).json()
        assert summary["totals"]["requests"] == 3
        usage = await env.usage("fake-a")
        assert summary["totals"]["input_tokens"] == usage["prompt_tokens"]
        assert summary["totals"]["output_tokens"] == usage["completion_tokens"]
        audit = (await env.client.get("/admin/audit", headers=ADMIN)).json()["data"]
        assert [e["action"] for e in audit] == ["key.create"]
