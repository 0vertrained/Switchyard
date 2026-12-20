"""Shadow picks and canary arms in the warehouse (Phase 5), from requests worked out by hand."""

from __future__ import annotations

import duckdb
import pytest
from conftest import OLD_LOG_SCHEMA, request, write_log
from switchyard_warehouse import cli
from switchyard_warehouse.load import DuckDBWarehouse, load_all
from test_models import LOADED_AT

GEMMA, HOME = "ollama-cloud/gemma4:31b", "home-gpu/gemma-4-31b"


def shadowed(n: int, pick: str, cost: float, pick_cost: float, **more: object) -> dict:
    return request(
        n,
        route="ensemble",
        provider="ollama-cloud",
        model="gemma4:31b",
        planned=GEMMA,
        shadow_policy="local-first",
        shadow_target=pick,
        cost_usd=cost,
        shadow_cost_usd=pick_cost,
        **more,
    )


def arm(n: int, which: str, **more: object) -> dict:
    return request(n, route="coder", arm=which, policy="cheap" if which == "canary" else "", **more)


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    root = tmp_path_factory.mktemp("policy")
    logs, evals, path = root / "logs", root / "evals", root / "wh" / "switchyard.duckdb"
    evals.mkdir()
    write_log(
        logs,
        [
            # The shadow policy would have sent two requests to the PC, and agreed on two.
            shadowed(1, HOME, 0.004, 0.001),
            shadowed(2, HOME, 0.006, 0.002),
            shadowed(3, GEMMA, 0.004, 0.004),
            shadowed(4, GEMMA, 0.002, 0.002),
            shadowed(5, HOME, 0.0, 0.0, cache_hit=True),  # free either way: left out
            # The canary: three requests, one failed and one answered after a fallback.
            arm(10, "canary", cost_usd=0.002, latency_ms=900.0),
            arm(
                11,
                "canary",
                status=502,
                outcome="error",
                cost_usd=0.0,
                error_type="all_targets_failed",
            ),
            arm(12, "canary", cost_usd=0.003, latency_ms=1300.0, fallbacks=1),
            arm(13, "static", cost_usd=0.004, latency_ms=1000.0),
            arm(14, "static", cost_usd=0.004, latency_ms=1200.0),
        ],
        "a",
    )
    # A file from before Phase 5, without the new columns.
    write_log(logs, [request(30, route="old")], "old", schema=OLD_LOG_SCHEMA)
    w = DuckDBWarehouse(path)
    load_all(w, logs, evals, LOADED_AT)
    w.close()
    with pytest.MonkeyPatch.context() as env:
        env.setenv("SWITCHYARD_WAREHOUSE_TARGET", "duckdb")
        env.setenv("SWITCHYARD_WAREHOUSE_DUCKDB", str(path))
        env.setenv("SWITCHYARD_WAREHOUSE_DATASET", "switchyard")
        assert cli.main(["build"]) == 0, "dbt build failed: see its output above"
        yield path


def rows(path, sql: str) -> list[tuple]:
    conn = duckdb.connect(str(path), read_only=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_shadow_picks_beside_what_was_planned(db) -> None:
    assert rows(
        db,
        "SELECT pick, agrees, requests, round(cost_usd, 6), round(pick_cost_usd, 6), "
        "round(saving_usd, 6) FROM switchyard_marts.shadow_picks ORDER BY pick",
    ) == [
        (HOME, False, 2, 0.01, 0.003, 0.007),
        (GEMMA, True, 2, 0.006, 0.006, 0.0),
    ]


def test_canary_arms_on_the_guards_numbers(db) -> None:
    assert rows(
        db,
        "SELECT arm, policy, requests, failed, round(failure_rate, 4), round(fallback_rate, 4), "
        "p50_latency_ms, round(cost_per_request_usd, 6) "
        "FROM switchyard_marts.canary_arms ORDER BY arm",
    ) == [
        ("canary", "cheap", 3, 1, 0.3333, 0.3333, 1100.0, 0.001667),
        ("static", "", 2, 0, 0.0, 0.0, 1100.0, 0.004),
    ]


def test_an_older_log_loads_with_no_policy(db) -> None:
    assert rows(
        db,
        "SELECT arm, policy, planned, shadow_policy, shadow_cost_usd "
        "FROM switchyard_marts.fct_requests WHERE route = 'old'",
    ) == [("", "", "", "", None)]
