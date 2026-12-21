"""The dbt models, built on DuckDB from fixtures whose answers are worked out by hand."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import date, datetime
from decimal import Decimal

import duckdb
import pytest
from conftest import request, result, write_grades, write_log, write_run
from switchyard_warehouse import cli
from switchyard_warehouse.load import DuckDBWarehouse, load_all
from switchyard_warehouse.reconcile import DayTotals, reconcile

LOADED_AT = datetime(2026, 12, 20, 12, 0)
SONNET, OPUS = "claude-sonnet-5-5", "claude-opus-5-5"


def traffic() -> list[dict]:
    return [
        request(1),
        request(2),
        request(3),
        request(4),
        request(5, status=502, outcome="error", cost_usd=0.0, error_type="upstream_timeout"),
        request(6, cache_hit=True, cost_usd=0.0),
        request(7, provider="ollama", model="glm-5.4", fallbacks=1, cost_usd=0.001),
        request(8, task="eval.judge", session="", model=OPUS, batch_id="b1", cost_usd=0.003),
    ]


def judged(scores: dict[str, int]) -> list[dict]:
    return [
        result(item, "recorded", judge_score=s, score=(s - 1) / 4, passed=s >= 4)
        for item, s in scores.items()
    ]


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    root = tmp_path_factory.mktemp("built")
    logs, evals, db = root / "logs", root / "evals", root / "wh" / "switchyard.duckdb"
    write_log(logs, traffic(), "a")
    write_log(logs, [request(2)], "b")  # req-002 written a second time
    write_log(logs, [request(240, request_id="req-009", session="run-2")], "c")  # the next day

    # Two judges on the recorded answers of four sampled requests:
    #   req-001  5 and 5  agree               5
    #   req-002  2 and 5  disputed, hand 4    4   (graded 2 first, then 4)
    #   req-003  3 and 4  disputed, no hand   not yet
    #   req-004  4 and 5  agree               4.5 (a hand grade of an agreed item is not used)
    write_run(
        evals,
        "ensemble-1-s",
        SONNET,
        judged({"req-001": 5, "req-002": 2, "req-003": 3, "req-004": 4}),
    )
    write_run(
        evals,
        "ensemble-1-o",
        OPUS,
        judged({"req-001": 5, "req-002": 5, "req-003": 4, "req-004": 5}),
        batch=True,
    )
    write_run(
        evals,
        "ensemble-1-c",
        SONNET,
        [
            result("req-001", "glm-5.4", judge_score=5, score=1.0, passed=True, cost_usd=0.002),
            result("req-002", "glm-5.4", judge_score=3, score=0.5, passed=False, cost_usd=0.002),
            result("req-003", "glm-5.4", judge_score=None, score=None, passed=None, cost_usd=0.002),
        ],
    )
    write_grades(
        evals,
        "ensemble-1",
        [
            ("req-002", 2, "2026-12-20T10:00:00+00:00"),
            ("req-004", 1, "2026-12-20T10:01:00+00:00"),
            ("req-002", 4, "2026-12-20T10:02:00+00:00"),
        ],
    )
    # A comparison's replay of the same prompts, answered by another model and judged later:
    # its grades are that model's, and must not settle (or unsettle) the requests above.
    kimi = [
        {**row, "suite": "ensemble-1-kimi", "answered_by": "ollama-cloud/kimi-k2.7-code"}
        for row in judged({"req-001": 1, "req-002": 1, "req-003": 1, "req-004": 1})
    ]
    later = LOADED_AT.timestamp() + 3600
    for run_id, judge in (("ensemble-1-kimi-x-judge1", SONNET), ("ensemble-1-kimi-x-judge2", OPUS)):
        folder = write_run(evals, run_id, judge, kimi)
        os.utime(folder / "summary.json", (later, later))
    write_grades(evals, "ensemble-1-kimi", [("req-003", 1, "2026-12-20T11:00:00+00:00")])

    w = DuckDBWarehouse(db)
    load_all(w, logs, evals, LOADED_AT)
    w.close()
    with pytest.MonkeyPatch.context() as env:
        env.setenv("SWITCHYARD_WAREHOUSE_TARGET", "duckdb")
        env.setenv("SWITCHYARD_WAREHOUSE_DUCKDB", str(db))
        env.setenv("SWITCHYARD_WAREHOUSE_DATASET", "switchyard")
        assert cli.main(["build"]) == 0, "dbt build failed: see its output above"
        yield db


def rows(db, sql: str) -> list[tuple]:
    conn = duckdb.connect(str(db), read_only=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_a_request_written_twice_is_counted_once(built):
    assert rows(
        built, "SELECT count(*), count(DISTINCT request_id) FROM switchyard_marts.fct_requests"
    ) == [(9, 9)]


def test_spend_adds_up_by_day(built):
    assert rows(
        built,
        "SELECT day, sum(requests), sum(billed_requests), sum(errors), sum(cache_hits), "
        "sum(batched_requests), round(sum(cost_usd), 6) "
        "FROM switchyard_marts.daily_spend GROUP BY day ORDER BY day",
    ) == [
        (date(2026, 12, 18), 8, 6, 1, 1, 1, 0.028),
        (date(2026, 12, 19), 1, 1, 0, 0, 0, 0.006),
    ]


def test_task_latency_leaves_out_errors_cache_hits_and_batches(built):
    (row,) = rows(
        built,
        "SELECT requests, errors, fell_back, p50_latency_ms, round(cost_usd, 6) "
        "FROM switchyard_marts.task_daily WHERE task = 'ensemble.coder' AND day = '2026-12-18'",
    )
    # Answered then and there: req-001..004 (1501..1504 ms) and req-007 (1507 ms).
    assert row == (7, 1, 1, 1503.0, 0.025)


def test_provider_health(built):
    assert rows(
        built,
        "SELECT provider, model, requests, errors, timeouts, answered_after_fallback "
        "FROM switchyard_marts.provider_health WHERE day = '2026-12-18' ORDER BY 1, 2",
    ) == [
        ("anthropic", OPUS, 1, 0, 0, 0),
        ("anthropic", SONNET, 5, 1, 1, 0),  # the cache hit is not the provider's
        ("ollama", "glm-5.4", 1, 0, 0, 1),
    ]


def test_sessions(built):
    assert rows(
        built,
        "SELECT session, requests, errors, seconds, round(cost_usd, 6) "
        "FROM switchyard_marts.sessions ORDER BY session",
    ) == [("run-1", 7, 1, 360, 0.025), ("run-2", 1, 0, 0, 0.006)]


def test_grades_are_settled_as_the_panel_settles_them(built):
    assert rows(
        built,
        "SELECT request_id, judges, hand_score, disputed, final_score, score, passed "
        "FROM switchyard_marts.graded_requests ORDER BY request_id",
    ) == [
        ("req-001", 2, None, False, 5.0, 1.0, True),
        ("req-002", 2, 4, True, 4.0, 0.75, True),
        ("req-003", 2, None, True, None, None, None),
        ("req-004", 2, 1, False, 4.5, 0.875, True),
    ]


def test_a_replays_grades_are_not_the_requests(built):
    assert rows(
        built,
        "SELECT count(*), count(DISTINCT suite) FROM switchyard_marts.request_grades",
    ) == [(10, 1)], "8 judgments and 2 hand grades, all from ensemble-1"


def test_quality_by_task_and_model_matches_the_panel_score(built):
    # The panel over the same answers: settled 5, 4.5 by the judges and 4 by hand.
    assert rows(
        built,
        "SELECT task, model, graded_requests, settled, mean_score, pass_rate "
        "FROM switchyard_marts.quality_by_task_model",
    ) == [("ensemble.coder", SONNET, 4, 3, 0.875, 1.0)]


def test_eval_scores_leave_out_unjudged_answers(built):
    assert rows(
        built,
        "SELECT model, items, answered, unjudged, mean_score, pass_rate, round(answer_cost_usd, 6) "
        "FROM switchyard_marts.eval_model_scores WHERE run_id = 'ensemble-1-c'",
    ) == [("glm-5.4", 3, 3, 1, 0.75, 0.5, 0.006)]
    assert rows(
        built,
        "SELECT run_id, judge_model, batch FROM switchyard_marts.eval_model_scores "
        "WHERE model = 'recorded' AND suite = 'ensemble-1' ORDER BY run_id",
    ) == [("ensemble-1-o", OPUS, True), ("ensemble-1-s", SONNET, False)]


def test_report_prints(built, capsys, monkeypatch):
    monkeypatch.setenv("SWITCHYARD_WAREHOUSE_DUCKDB", str(built))
    assert cli.main(["report"]) == 0
    out = capsys.readouterr().out
    assert "Spend by day" in out and "2026-12-18" in out and "ensemble.coder" in out


def test_sql_prints_json_lines_for_other_tools(built, capsys, monkeypatch):
    monkeypatch.setenv("SWITCHYARD_WAREHOUSE_DUCKDB", str(built))
    query = (
        "SELECT request_id, cost_usd, day FROM switchyard_marts.fct_requests ORDER BY request_id"
    )
    assert cli.main(["sql", "--jsonl", query]) == 0
    lines = capsys.readouterr().out.splitlines()
    first = json.loads(lines[0])
    assert first == {"request_id": "req-001", "cost_usd": 0.006, "day": "2026-12-18"}


def test_reconcile_finds_the_days_that_differ():
    before = datetime(2026, 12, 20, 11, 55)
    ledger = {date(2026, 12, 18): DayTotals(3, 0.01), date(2026, 12, 19): DayTotals(2, 0.02)}
    warehouse = {
        date(2026, 12, 18): DayTotals(3, 0.01 + 1e-9),
        date(2026, 12, 19): DayTotals(1, 0.01),
    }
    ids = {date(2026, 12, 19): ({"a", "b"}, {"a"})}

    result = reconcile(before, ledger, warehouse, lambda d: ids[d][0], lambda d: ids[d][1])

    assert [d.day for d in result.differences] == [date(2026, 12, 19)]
    assert result.differences[0].only_in_ledger == ["b"]
    assert "only in the ledger: b" in str(result)
    assert reconcile(before, ledger, ledger, set, set).ok


@pytest.mark.postgres
def test_reconcile_against_a_ledger(built, monkeypatch, capsys):
    url = os.environ.get("SWITCHYARD_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set SWITCHYARD_TEST_DATABASE_URL to a PostgreSQL database")
    import asyncpg

    schema = "warehouse_reconcile_test"

    async def ledger_with(ids: list[str]) -> None:
        conn = await asyncpg.connect(url)
        try:
            await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE; CREATE SCHEMA {schema}")
            await conn.execute(
                f"CREATE TABLE {schema}.requests (request_id text PRIMARY KEY, "
                "ts timestamptz NOT NULL, day date NOT NULL, cost_usd numeric(16, 8) NOT NULL)"
            )
            by_id = {r["request_id"]: r for r in traffic()} | {
                "req-009": request(240, request_id="req-009")
            }
            await conn.executemany(
                f"INSERT INTO {schema}.requests VALUES ($1, $2, $3, $4)",
                [
                    (i, by_id[i]["ts"], by_id[i]["ts"].date(), Decimal(str(by_id[i]["cost_usd"])))
                    for i in ids
                ],
            )
        finally:
            await conn.close()

    everything = [f"req-00{n}" for n in range(1, 10)]
    monkeypatch.setenv("SWITCHYARD_WAREHOUSE_DUCKDB", str(built))
    monkeypatch.setenv("SWITCHYARD_DATABASE_URL", f"{url}?search_path={schema}")

    asyncio.run(ledger_with(everything))
    assert cli.main(["reconcile"]) == 0
    assert "agrees on every day" in capsys.readouterr().out

    asyncio.run(ledger_with([i for i in everything if i != "req-003"]))
    assert cli.main(["reconcile"]) == 1
    out = capsys.readouterr().out
    assert "2026-12-18" in out and "only in the warehouse: req-003" in out
