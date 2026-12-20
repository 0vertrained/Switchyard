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
from switchyard_gateway.records import BatchRecord, RequestRecord, Sample, utcnow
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
            "DROP TABLE IF EXISTS api_keys, requests, samples, batches, audit_log, replicas "
            "CASCADE;"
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


async def test_schema_adds_new_columns_to_an_older_database() -> None:
    """A database made before sessions, samples and batches existed gains them at startup."""
    assert DSN is not None
    await _wipe()
    conn = await asyncpg.connect(DSN)
    try:
        await conn.execute(
            "CREATE TABLE api_keys (key_id text PRIMARY KEY, name text NOT NULL, "
            "team text NOT NULL, salt text NOT NULL, secret_hash text NOT NULL, "
            "allowed_models text[] NOT NULL, "
            "rpm integer NOT NULL, daily_budget_usd numeric(14, 6), sensitive boolean NOT NULL, "
            "redact boolean NOT NULL, created_at timestamptz NOT NULL, revoked_at timestamptz);"
            # The requests table as Phase 1 made it, without the session column.
            "CREATE TABLE requests (request_id text PRIMARY KEY, ts timestamptz NOT NULL, "
            "day date NOT NULL, key_id text NOT NULL, team text NOT NULL, task text NOT NULL, "
            "route text NOT NULL, provider text NOT NULL, model text NOT NULL, "
            "status integer NOT NULL, outcome text NOT NULL, stream boolean NOT NULL, "
            "input_tokens integer NOT NULL, output_tokens integer NOT NULL, "
            "usage_estimated boolean NOT NULL, cost_usd numeric(16, 8) NOT NULL, "
            "latency_ms double precision NOT NULL, ttft_ms double precision, "
            "upstream_ms double precision, overhead_ms double precision, "
            "cache_hit boolean NOT NULL, fallbacks integer NOT NULL, "
            "policy_version text NOT NULL, prompt_hash text NOT NULL, error_type text, "
            "replica_id text NOT NULL);"
        )
    finally:
        await conn.close()
    pg = PostgresStore(DSN)
    await pg.start()
    try:
        columns = {
            (r["table_name"], r["column_name"])
            for r in await pg.pool.fetch(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_name IN ('api_keys', 'requests')"
            )
        }
        assert ("api_keys", "sample_rate") in columns
        assert ("requests", "session") in columns
        assert ("requests", "batch_id") in columns
    finally:
        await pg.close()


async def test_key_updates_are_audited(store: PostgresStore) -> None:
    record, _ = keylib.new_key(name="ensemble", team="agents")
    await store.create_key(record, "test")
    updated = await store.update_key(
        record.key_id, {"rpm": 120, "sample_rate": 0.25, "daily_budget_usd": None}, "test"
    )
    assert updated is not None
    assert (updated.rpm, updated.sample_rate, updated.daily_budget_usd) == (120, 0.25, None)
    (entry, *_) = await store.list_audit(10)
    assert entry["action"] == "key.update" and entry["detail"]["rpm"] == 120
    with pytest.raises(ValueError, match="cannot change"):
        await store.update_key(record.key_id, {"team": "other"}, "test")
    with pytest.raises(asyncpg.CheckViolationError):
        await store.update_key(record.key_id, {"sample_rate": 2.0}, "test")
    await store.revoke_key(record.key_id, "test")
    assert await store.update_key(record.key_id, {"rpm": 5}, "test") is None


async def test_sessions_and_tasks_are_summed(store: PostgresStore) -> None:
    batch = [
        _record("a1", "k1", 0.25, session="run:1", task="ensemble.developer.change_set"),
        _record("a2", "k1", 0.50, session="run:1", task="ensemble.reviewer.review", fallbacks=1),
        _record("a3", "k1", 0.0, session="run:1", task="ensemble.reviewer.review", cache_hit=True),
        _record("a4", "k2", 1.00, session="run:2", task="ensemble.developer.change_set"),
        _record("a5", "k2", 0.0, session="", task="untagged", outcome="error", status=502),
    ]
    await store.insert_requests(batch)
    today = utcnow().date()
    detail = await store.session_detail("run:1")
    assert detail is not None
    totals = detail["totals"]
    assert (totals["requests"], totals["cache_hits"], totals["fell_back"]) == (3, 1, 1)
    assert totals["cost_usd"] == pytest.approx(0.75)
    assert totals["input_tokens"] == 20, "the cache hit is not billed"
    assert [t["task"] for t in detail["by_task"]] == [
        "ensemble.developer.change_set",
        "ensemble.reviewer.review",
    ]
    assert await store.session_detail("run:none") is None
    sessions = await store.sessions_summary(today)
    assert {s["session"] for s in sessions} == {"run:1", "run:2"}
    only_k2 = await store.sessions_summary(today, ["k2"])
    assert [s["session"] for s in only_k2] == ["run:2"]
    tasks = {t["task"]: t for t in await store.tasks_summary(today)}
    assert tasks["ensemble.developer.change_set"]["requests"] == 2
    assert tasks["untagged"]["errors"] == 1
    assert tasks["ensemble.developer.change_set"]["p50_latency_ms"] == 12.5


async def test_samples_are_kept_listed_deleted_and_purged(store: PostgresStore) -> None:
    def sample(request_id: str, key_id: str, age_days: float = 0) -> Sample:
        return Sample(
            request_id=request_id,
            ts=utcnow() - timedelta(days=age_days),
            key_id=key_id,
            team="agents",
            task="ensemble.architect.architecture",
            session="run:1",
            route="default",
            provider="fake-a",
            model="fake-small",
            outcome="ok",
            messages='[{"role": "user", "content": "hello [EMAIL]"}]',
            response="hi",
            redactions=1,
        )

    await store.insert_samples([sample("s1", "k1"), sample("s2", "k1", 40), sample("s3", "k2")])
    await store.insert_samples([sample("s1", "k1")])  # a retried batch adds nothing
    listed = await store.list_samples(None, None, 10)
    assert len(listed) == 3 and listed[-1]["request_id"] == "s2", "newest first"
    assert len(await store.list_samples("k1", "ensemble.architect.architecture", 10)) == 2
    assert await store.purge_samples(utcnow() - timedelta(days=30)) == 1
    assert await store.delete_samples("k1", "test") == 1
    assert [s["request_id"] for s in await store.list_samples(None, None, 10)] == ["s3"]
    (entry, *_) = await store.list_audit(10)
    assert entry["action"] == "samples.delete" and entry["detail"] == {"deleted": 1}


def _batch(batch_id: str, key_id: str, estimate: float, **changes: object) -> BatchRecord:
    record = BatchRecord(
        batch_id=batch_id,
        ts=utcnow(),
        key_id=key_id,
        team="tests",
        task="eval.judge",
        session="eval:run-1",
        route="claude/claude-model",
        provider="claude",
        model="claude-model",
        provider_batch_id=f"msgbatch_{batch_id}",
        items=[{"custom_id": "a", "prompt_hash": "h1"}, {"custom_id": "b", "prompt_hash": "h2"}],
        estimate_usd=estimate,
    )
    return replace(record, **changes)  # type: ignore[arg-type]


async def test_batches_are_kept_reserved_and_counted_once(store: PostgresStore) -> None:
    await store.create_batch(_batch("b1", "k1", 0.40, idempotency_key="run-1-judge-0"))
    await store.create_batch(_batch("b2", "k1", 0.10))
    await store.create_batch(_batch("b3", "k2", 1.00))
    with pytest.raises(asyncpg.UniqueViolationError):
        await store.create_batch(_batch("b4", "k1", 0.10, idempotency_key="run-1-judge-0"))
    kept = await store.get_batch("b1")
    assert kept is not None and kept.items[1] == {"custom_id": "b", "prompt_hash": "h2"}
    assert kept.status == "open" and kept.estimate_usd == pytest.approx(0.40)
    found = await store.find_batch("k1", "run-1-judge-0")
    assert found is not None and found.batch_id == "b1"
    assert await store.find_batch("k2", "run-1-judge-0") is None, "keys do not share names"
    assert await store.find_batch("k1", "") is None
    assert await store.open_batch_estimates() == pytest.approx({"k1": 0.50, "k2": 1.00})

    assert await store.account_batch("b1", 0.12, utcnow()) is True
    assert await store.account_batch("b1", 0.12, utcnow()) is False, "counted once only"
    assert [b.batch_id for b in await store.open_batches()] == ["b2", "b3"]
    assert await store.open_batch_estimates() == pytest.approx({"k1": 0.10, "k2": 1.00})
    await store.mark_batch_deleted("b1")
    done = await store.get_batch("b1")
    assert done is not None and done.deleted and done.status == "accounted"
    assert done.cost_usd == pytest.approx(0.12)


async def test_batched_requests_carry_their_batch_id(store: PostgresStore) -> None:
    await store.insert_requests(
        [_record("r1", "k1", 0.1, batch_id="batch_1"), _record("r2", "k1", 0.1)]
    )
    conn = await asyncpg.connect(DSN)
    try:
        rows = await conn.fetch("SELECT request_id, batch_id FROM requests ORDER BY request_id")
    finally:
        await conn.close()
    assert [(r["request_id"], r["batch_id"]) for r in rows] == [("r1", "batch_1"), ("r2", "")]
