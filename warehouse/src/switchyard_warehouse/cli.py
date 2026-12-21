"""switchyard-warehouse: load the request logs and eval results, build the models, check them.

    switchyard-warehouse run         load what is new, then build and test the models
    switchyard-warehouse load        load only
    switchyard-warehouse build       build and test the models only (dbt build)
    switchyard-warehouse reconcile   check the warehouse against the gateway's ledger
    switchyard-warehouse report      a short summary from the models
    switchyard-warehouse sql QUERY   run a query (read only on DuckDB) and print the rows

Where things are, from the environment:
    SWITCHYARD_WAREHOUSE_TARGET    duckdb (default) or bigquery
    SWITCHYARD_WAREHOUSE_LOGS      the request-log folder (data/request-logs)
    SWITCHYARD_WAREHOUSE_EVALS     the eval results folder (data/evals)
    SWITCHYARD_WAREHOUSE_DUCKDB    the DuckDB file (data/warehouse/switchyard.duckdb)
    SWITCHYARD_WAREHOUSE_DATASET   the name the datasets start with (switchyard)
    SWITCHYARD_BQ_PROJECT          for bigquery: the Google Cloud project
    SWITCHYARD_BQ_LOCATION         for bigquery: where the datasets live (US)
    SWITCHYARD_DATABASE_URL        for reconcile: the gateway's Postgres ledger
    SWITCHYARD_WAREHOUSE_SETTLING_SECONDS
                                   for reconcile: requests this close to the last load are
                                   left out, as the log may not have them yet (300)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from .load import BigQueryWarehouse, DuckDBWarehouse, Warehouse, load_all
from .reconcile import SETTLING, DayTotals, Ledger, reconcile

HERE = Path(__file__).resolve()


def _env(name: str, default: str) -> str:
    return os.environ.get(name) or default


def target() -> str:
    chosen = _env("SWITCHYARD_WAREHOUSE_TARGET", "duckdb")
    if chosen not in ("duckdb", "bigquery"):
        raise SystemExit(f"SWITCHYARD_WAREHOUSE_TARGET is {chosen!r}: use duckdb or bigquery.")
    return chosen


def dataset() -> str:
    return _env("SWITCHYARD_WAREHOUSE_DATASET", "switchyard")


def duckdb_path() -> Path:
    return Path(_env("SWITCHYARD_WAREHOUSE_DUCKDB", "data/warehouse/switchyard.duckdb")).resolve()


def dbt_project() -> Path:
    found = os.environ.get("SWITCHYARD_WAREHOUSE_DBT")
    return Path(found).resolve() if found else HERE.parents[2] / "dbt"


def open_warehouse(read_only: bool = False) -> Warehouse:
    if target() == "duckdb":
        return DuckDBWarehouse(duckdb_path(), dataset(), read_only=read_only)
    project = os.environ.get("SWITCHYARD_BQ_PROJECT")
    if not project:
        raise SystemExit("Set SWITCHYARD_BQ_PROJECT to the Google Cloud project to load into.")
    return BigQueryWarehouse(project, dataset(), _env("SWITCHYARD_BQ_LOCATION", "US"))


def cmd_load(_: argparse.Namespace) -> int:
    logs = Path(_env("SWITCHYARD_WAREHOUSE_LOGS", "data/request-logs"))
    evals = Path(_env("SWITCHYARD_WAREHOUSE_EVALS", "data/evals"))
    warehouse = open_warehouse()
    try:
        print(load_all(warehouse, logs, evals))
    finally:
        warehouse.close()
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    from dbt.cli.main import dbtRunner

    project = dbt_project()
    # dbt writes its compiled SQL and logs as it goes; the project folder may be read-only.
    work = Path(_env("SWITCHYARD_WAREHOUSE_DBT_WORK", str(duckdb_path().parent / "dbt")))
    os.environ.setdefault("SWITCHYARD_WAREHOUSE_DUCKDB", str(duckdb_path()))
    os.environ.setdefault("DO_NOT_TRACK", "1")
    command = [
        args.dbt_command,
        "--project-dir",
        str(project),
        "--profiles-dir",
        str(project),
        "--target",
        target(),
        "--target-path",
        str(work / "target"),
        "--log-path",
        str(work / "logs"),
        *([] if sys.stdout.isatty() else ["--no-use-colors"]),
        *args.dbt_args,
    ]
    try:
        result = dbtRunner().invoke(command)
    finally:
        if target() == "duckdb":
            # dbt-duckdb keeps the file open after a run; free it for whatever comes next.
            from dbt.adapters.duckdb.connections import DuckDBConnectionManager

            DuckDBConnectionManager.close_all_connections()
    return 0 if result.success else 1


def cmd_run(args: argparse.Namespace) -> int:
    if not args.every:
        return cmd_load(args) or cmd_build(args)
    # On a schedule: a failed run is reported and the next one tried; only a stop ends it.
    done = 0
    while True:
        started = datetime.now(UTC)
        try:
            status = cmd_load(args) or cmd_build(args)
        except (Exception, SystemExit) as exc:
            status = 1
            print(f"{started:%Y-%m-%d %H:%M} UTC: the run failed: {exc}", flush=True)
        took = (datetime.now(UTC) - started).total_seconds()
        word = "done" if status == 0 else "failed"
        print(f"{started:%Y-%m-%d %H:%M} UTC: {word} in {took:.0f} s", flush=True)
        done += 1
        if args.times and done >= args.times:
            return status
        time.sleep(max(0.0, args.every - took))


def cmd_reconcile(_: argparse.Namespace) -> int:
    url = os.environ.get("SWITCHYARD_DATABASE_URL")
    if not url:
        raise SystemExit("Set SWITCHYARD_DATABASE_URL to the gateway's Postgres to reconcile with.")
    warehouse = open_warehouse(read_only=True)
    try:
        loaded = warehouse.query(
            f"SELECT max(_loaded_at) FROM {warehouse.relation('raw', 'requests')}"
        )[0][0]
        if loaded is None:
            print("Nothing is loaded yet: run switchyard-warehouse load first.")
            return 1
        settling = os.environ.get("SWITCHYARD_WAREHOUSE_SETTLING_SECONDS")
        before = loaded - (timedelta(seconds=float(settling)) if settling else SETTLING)
        facts = warehouse.relation("marts", "fct_requests")
        rows = warehouse.query(
            f"SELECT day, count(*), sum(cost_usd) FROM {facts} WHERE ts < ? GROUP BY day",
            [before],
        )
        ours = {row[0]: DayTotals(int(row[1]), float(row[2] or 0)) for row in rows}
        ledger = Ledger(url)
        aware = before.replace(tzinfo=UTC)
        theirs = asyncio.run(ledger.totals(aware))

        def warehouse_ids(day: date) -> set[str]:
            found = warehouse.query(
                f"SELECT request_id FROM {facts} WHERE day = ? AND ts < ?", [day, before]
            )
            return {row[0] for row in found}

        def ledger_ids(day: date) -> set[str]:
            return asyncio.run(ledger.ids(day, aware))

        result = reconcile(before, theirs, ours, ledger_ids, warehouse_ids)
    finally:
        warehouse.close()
    print(result)
    return 0 if result.ok else 1


def cmd_sql(args: argparse.Namespace) -> int:
    warehouse = open_warehouse(read_only=True)
    try:
        names, rows = warehouse.query_named(args.query)
    finally:
        warehouse.close()
    if args.jsonl:
        # One JSON object a row, for other tools to read: dates and times as ISO text.
        for row in rows:
            print(json.dumps(dict(zip(names, row, strict=True)), default=str))
        return 0
    print(_table(names, rows) if names else "Done.")
    return 0


def cmd_report(_: argparse.Namespace) -> int:
    warehouse = open_warehouse(read_only=True)
    try:
        for title, sql, header in _report_queries(warehouse):
            rows = warehouse.query(sql)
            print(f"\n{title}")
            if not rows:
                print("  (nothing yet)")
                continue
            print(_table(header, rows))
    finally:
        warehouse.close()
    return 0


def _report_queries(w: Warehouse) -> list[tuple[str, str, list[str]]]:
    return [
        (
            "Spend by day",
            f"SELECT day, sum(requests), sum(errors), round(sum(cost_usd), 4) "
            f"FROM {w.relation('marts', 'daily_spend')} GROUP BY day ORDER BY day DESC LIMIT 14",
            ["day", "requests", "errors", "cost $"],
        ),
        (
            "Costliest tasks",
            f"SELECT task, sum(requests), round(sum(cost_usd), 4), "
            f"round(avg(p50_latency_ms)) FROM {w.relation('marts', 'task_daily')} "
            f"GROUP BY task ORDER BY sum(cost_usd) DESC LIMIT 10",
            ["task", "requests", "cost $", "p50 ms"],
        ),
        (
            "Eval runs",
            f"SELECT run_id, model, items, round(mean_score, 3), round(pass_rate, 3), "
            f"round(answer_cost_usd + judge_cost_usd, 4) "
            f"FROM {w.relation('marts', 'eval_model_scores')} ORDER BY finished_at DESC LIMIT 10",
            ["run", "model", "items", "score", "passed", "cost $"],
        ),
        (
            "Quality by task and model (graded traffic)",
            f"SELECT task, model, graded_requests, settled, round(mean_score, 3), "
            f"round(pass_rate, 3), round(mean_cost_usd, 5) "
            f"FROM {w.relation('marts', 'quality_by_task_model')} "
            f"ORDER BY graded_requests DESC LIMIT 15",
            ["task", "model", "graded", "settled", "score", "passed", "$ each"],
        ),
    ]


def _table(header: list[str], rows: list[tuple]) -> str:
    cells = [header, *[["" if v is None else str(v) for v in row] for row in rows]]
    widths = [max(len(row[i]) for row in cells) for i in range(len(header))]
    return "\n".join(
        "  " + "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        for row in cells
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="switchyard-warehouse",
        description="Load Switchyard's request logs and eval results, and model them with dbt.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("\n\n", 1)[1],
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("load", help="load what is new").set_defaults(run=cmd_load)
    for name, run, text in (
        ("build", cmd_build, "build and test the models"),
        ("run", cmd_run, "load, then build and test the models"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument(
            "--dbt-command", default="build", help="the dbt command to run (default: build)"
        )
        command.epilog = "Other options are passed on to dbt, such as --select daily_spend+."
        command.set_defaults(run=run, passes_to_dbt=True, every=0.0, times=0)
        if name == "run":
            command.add_argument(
                "--every", type=float, default=0.0, help="run again every this many seconds"
            )
            command.add_argument("--times", type=int, default=0, help="with --every, stop after")
    commands.add_parser("reconcile", help="check against the ledger").set_defaults(
        run=cmd_reconcile
    )
    commands.add_parser("report", help="a short summary").set_defaults(run=cmd_report)
    sql = commands.add_parser("sql", help="run a query and print what it returns")
    sql.add_argument("query", help="the query, such as SELECT * FROM switchyard_marts.sessions")
    sql.add_argument("--jsonl", action="store_true", help="one JSON object a row, not a table")
    sql.set_defaults(run=cmd_sql)
    # Options this command does not know go on to dbt, such as --select daily_spend+.
    args, rest = parser.parse_known_args(argv)
    if rest and not getattr(args, "passes_to_dbt", False):
        parser.error(f"unrecognized arguments: {' '.join(rest)}")
    args.dbt_args = rest
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
