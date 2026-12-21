"""Loading the raw tables, again and again without loading anything twice.

A request-log file is loaded once: every row carries the file it came from, and a file
already in the table is skipped. The rows are the record, so there is no separate list of
loaded files to fall out of step with them. An eval run, or a suite's hand grades, is loaded
again in its place when its files change: its marker row (in eval_runs, or on every grade)
is deleted first and written last, so an interrupted load leaves the run unmarked and the
next load does it over. On DuckDB the whole change is one transaction as well.
"""

from __future__ import annotations

import contextlib
import io
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Protocol

import pyarrow as pa
import pyarrow.parquet as pq

from .schema import (
    EVAL_RESULTS,
    EVAL_RUNS,
    GRADES,
    REQUESTS,
    TABLES,
    Table,
    bigquery_type,
    duckdb_type,
    normalize,
)
from .sources import eval_runs, grade_files, request_logs

# Request-log files per load, so a long backlog is not held in memory at once.
FILES_PER_LOAD = 500


class Warehouse(Protocol):
    def ensure_tables(self) -> None: ...

    def loaded_files(self) -> set[str]: ...

    def fingerprints(self, table: Table, key: str) -> dict[str, str]: ...

    def append(self, table: Table, rows: pa.Table) -> None: ...

    def delete(self, table: Table, key: str, value: str) -> None: ...

    def transaction(self) -> contextlib.AbstractContextManager[None]: ...

    def relation(self, layer: str, name: str) -> str: ...

    def query(self, sql: str, params: list[Any] | None = None) -> list[tuple[Any, ...]]: ...

    def query_named(self, sql: str) -> tuple[list[str], list[tuple[Any, ...]]]: ...

    def close(self) -> None: ...


@dataclass
class LoadReport:
    files: int = 0
    requests: int = 0
    runs: int = 0
    results: int = 0
    grade_files: int = 0
    grades: int = 0
    unchanged_runs: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        return (
            f"Loaded {self.requests} requests from {self.files} new request-log files, "
            f"{self.runs} eval runs ({self.results} results), and {self.grades} hand grades "
            f"from {self.grade_files} suites."
        )


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def load_all(
    warehouse: Warehouse, logs: Path, evals: Path, now: datetime | None = None
) -> LoadReport:
    now = now or utcnow()
    report = LoadReport()
    warehouse.ensure_tables()

    done = warehouse.loaded_files()
    new = [(name, path) for name, path in request_logs(logs) if name not in done]
    for start in range(0, len(new), FILES_PER_LOAD):
        chunk = new[start : start + FILES_PER_LOAD]
        rows = pa.concat_tables(
            [
                normalize(pq.read_table(path), REQUESTS, {"_file": name, "_loaded_at": now})
                for name, path in chunk
            ]
        )
        with warehouse.transaction():
            warehouse.append(REQUESTS, rows)
        report.files += len(chunk)
        report.requests += rows.num_rows

    seen = warehouse.fingerprints(EVAL_RUNS, "run_id")
    for run in eval_runs(evals):
        if seen.get(run.run_id) == run.fingerprint:
            report.unchanged_runs.append(run.run_id)
            continue
        source = {"_file": f"{run.run_id}/results.parquet", "_loaded_at": now}
        results = normalize(run.results(), EVAL_RESULTS, {**source, "run_id": run.run_id})
        marker = normalize(
            pa.Table.from_pylist([_run_row(run.run_id, run.summary, run.finished_at)]),
            EVAL_RUNS,
            {
                "_fingerprint": run.fingerprint,
                "_file": f"{run.run_id}/summary.json",
                "_loaded_at": now,
            },
        )
        with warehouse.transaction():
            warehouse.delete(EVAL_RUNS, "run_id", run.run_id)
            warehouse.delete(EVAL_RESULTS, "run_id", run.run_id)
            warehouse.append(EVAL_RESULTS, results)
            warehouse.append(EVAL_RUNS, marker)
        report.runs += 1
        report.results += results.num_rows

    graded = warehouse.fingerprints(GRADES, "suite")
    for grades in grade_files(evals):
        if graded.get(grades.suite) == grades.fingerprint or not grades.rows:
            continue
        rows = normalize(
            pa.Table.from_pylist(grades.rows),
            GRADES,
            {
                "suite": grades.suite,
                "_fingerprint": grades.fingerprint,
                "_file": f"grades/{grades.suite}.jsonl",
                "_loaded_at": now,
            },
        )
        with warehouse.transaction():
            warehouse.delete(GRADES, "suite", grades.suite)
            warehouse.append(GRADES, rows)
        report.grade_files += 1
        report.grades += rows.num_rows
    return report


def _run_row(run_id: str, summary: dict[str, Any], finished_at: datetime) -> dict[str, Any]:
    spec = summary.get("spec") or {}
    return {
        "run_id": run_id,
        "suite": summary.get("suite"),
        "grader": summary.get("grader"),
        "judge_model": summary.get("judge_model") or "",
        "models": ",".join(spec.get("models") or [m["model"] for m in summary.get("models", [])]),
        "cap_usd": summary.get("cap_usd"),
        "spent_usd": summary.get("spent_usd"),
        "stopped_at_cap": summary.get("stopped_at_cap"),
        "not_run": summary.get("not_run"),
        "batch": bool(spec.get("batch", False)),
        "finished_at": finished_at,
    }


def _check_name(name: str) -> str:
    """Names in SQL here are the loader's own, never input; this keeps it that way."""
    if not name.replace("_", "").isalnum():
        raise ValueError(f"not a plain name: {name!r}")
    return name


class DuckDBWarehouse:
    """The warehouse in one DuckDB file, for this machine."""

    def __init__(
        self,
        path: Path,
        dataset: str = "switchyard",
        read_only: bool = False,
        wait_seconds: float = 180.0,
    ) -> None:
        import duckdb

        if read_only and not path.exists():
            raise SystemExit(f"No warehouse at {path} yet: load it first.")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.dataset = _check_name(dataset)
        self.raw = f"{self.dataset}_raw"
        # One process at a time may have the file open. Another one, such as the hourly load,
        # holds it for a minute or so: wait for it rather than fail.
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                self.conn = duckdb.connect(str(path), read_only=read_only)
                break
            except duckdb.IOException as exc:
                if "lock" not in str(exc).lower() or time.monotonic() > deadline:
                    raise SystemExit(
                        f"The warehouse at {path} is in use by another process; try again "
                        "once it is done (the hourly load takes a minute or two)."
                    ) from exc
                time.sleep(1.0)

    def _table(self, table: Table) -> str:
        return f'"{self.raw}"."{_check_name(table.name)}"'

    def ensure_tables(self) -> None:
        self.conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.raw}"')
        for table in TABLES:
            columns = ", ".join(f'"{n}" {duckdb_type(k)}' for n, k in table.columns)
            self.conn.execute(f"CREATE TABLE IF NOT EXISTS {self._table(table)} ({columns})")
            have = {
                row[0]
                for row in self.conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = ? AND table_name = ?",
                    [self.raw, table.name],
                ).fetchall()
            }
            for name, kind in table.columns:
                if name not in have:  # a column added in a later version of the loader
                    self.conn.execute(
                        f'ALTER TABLE {self._table(table)} ADD COLUMN "{name}" {duckdb_type(kind)}'
                    )

    def loaded_files(self) -> set[str]:
        rows = self.conn.execute(f"SELECT DISTINCT _file FROM {self._table(REQUESTS)}")
        return {row[0] for row in rows.fetchall()}

    def fingerprints(self, table: Table, key: str) -> dict[str, str]:
        rows = self.conn.execute(
            f'SELECT DISTINCT "{_check_name(key)}", _fingerprint FROM {self._table(table)}'
        ).fetchall()
        return {row[0]: row[1] for row in rows}

    def append(self, table: Table, rows: pa.Table) -> None:
        self.conn.register("incoming", rows)
        try:
            self.conn.execute(f"INSERT INTO {self._table(table)} BY NAME SELECT * FROM incoming")
        finally:
            self.conn.unregister("incoming")

    def delete(self, table: Table, key: str, value: str) -> None:
        self.conn.execute(
            f'DELETE FROM {self._table(table)} WHERE "{_check_name(key)}" = ?', [value]
        )

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        self.conn.begin()
        try:
            yield
        except BaseException:
            self.conn.rollback()
            raise
        self.conn.commit()

    def relation(self, layer: str, name: str) -> str:
        return f'"{self.dataset}_{_check_name(layer)}"."{_check_name(name)}"'

    def query(self, sql: str, params: list[Any] | None = None) -> list[tuple[Any, ...]]:
        return self.conn.execute(sql, params or []).fetchall()

    def query_named(self, sql: str) -> tuple[list[str], list[tuple[Any, ...]]]:
        cursor = self.conn.execute(sql)
        return [c[0] for c in cursor.description or []], cursor.fetchall()

    def close(self) -> None:
        self.conn.close()


class BigQueryWarehouse:
    """The shared warehouse, in BigQuery. Load jobs are free; the loader's own queries read
    only the _file and _fingerprint columns, so they cost next to nothing."""

    def __init__(
        self, project: str, dataset: str = "switchyard", location: str = "US", client: Any = None
    ) -> None:
        from google.cloud import bigquery

        self.bq = bigquery
        self.location = location
        self.client = client or bigquery.Client(project=project, location=location)
        self.project = project
        self.base = _check_name(dataset)
        self.dataset = f"{project}.{self.base}_raw"

    def _id(self, table: Table) -> str:
        return f"{self.dataset}.{_check_name(table.name)}"

    def _schema(self, table: Table) -> list[Any]:
        return [self.bq.SchemaField(n, bigquery_type(k)) for n, k in table.columns]

    def ensure_tables(self) -> None:
        dataset = self.bq.Dataset(self.dataset)
        dataset.location = self.location
        self.client.create_dataset(dataset, exists_ok=True)
        for table in TABLES:
            wanted = self.bq.Table(self._id(table), schema=self._schema(table))
            if table is REQUESTS:
                wanted.time_partitioning = self.bq.TimePartitioning(field="ts")
            self.client.create_table(wanted, exists_ok=True)
            current = self.client.get_table(self._id(table))
            have = {f.name for f in current.schema}
            added = [f for f in self._schema(table) if f.name not in have]
            if added:  # columns added in a later version of the loader
                current.schema = [*current.schema, *added]
                self.client.update_table(current, ["schema"])

    def _query(self, sql: str, **params: str) -> list[Any]:
        config = self.bq.QueryJobConfig(
            query_parameters=[
                self.bq.ScalarQueryParameter(k, "STRING", v) for k, v in params.items()
            ]
        )
        return list(self.client.query(sql, job_config=config).result())

    def relation(self, layer: str, name: str) -> str:
        return f"`{self.project}.{self.base}_{_check_name(layer)}.{_check_name(name)}`"

    def query(self, sql: str, params: list[Any] | None = None) -> list[tuple[Any, ...]]:
        # Positional parameters, as DuckDB takes them: ? in order.
        config = self.bq.QueryJobConfig(
            query_parameters=[
                self.bq.ScalarQueryParameter(None, _bq_param_type(v), v) for v in params or []
            ]
        )
        return [tuple(row.values()) for row in self.client.query(sql, job_config=config).result()]

    def query_named(self, sql: str) -> tuple[list[str], list[tuple[Any, ...]]]:
        result = self.client.query(sql).result()
        return [f.name for f in result.schema], [tuple(row.values()) for row in result]

    def loaded_files(self) -> set[str]:
        return {row[0] for row in self._query(f"SELECT DISTINCT _file FROM `{self._id(REQUESTS)}`")}

    def fingerprints(self, table: Table, key: str) -> dict[str, str]:
        rows = self._query(
            f"SELECT DISTINCT {_check_name(key)}, _fingerprint FROM `{self._id(table)}`"
        )
        return {row[0]: row[1] for row in rows}

    def append(self, table: Table, rows: pa.Table) -> None:
        # BigQuery reads a zoneless Parquet timestamp as a DATETIME; these are UTC instants.
        columns = [
            c.cast(pa.timestamp("us", tz="UTC")) if pa.types.is_timestamp(c.type) else c
            for c in rows.columns
        ]
        buffer = io.BytesIO()
        pq.write_table(pa.Table.from_arrays(columns, names=rows.column_names), buffer)
        buffer.seek(0)
        config = self.bq.LoadJobConfig(
            source_format=self.bq.SourceFormat.PARQUET,
            write_disposition=self.bq.WriteDisposition.WRITE_APPEND,
            schema=self._schema(table),
        )
        self.client.load_table_from_file(buffer, self._id(table), job_config=config).result()

    def delete(self, table: Table, key: str, value: str) -> None:
        self._query(
            f"DELETE FROM `{self._id(table)}` WHERE {_check_name(key)} = @value", value=value
        )

    def transaction(self) -> contextlib.AbstractContextManager[None]:
        return contextlib.nullcontext()

    def close(self) -> None:
        self.client.close()


def _bq_param_type(value: Any) -> str:
    if isinstance(value, bool):
        return "BOOL"
    if isinstance(value, int):
        return "INT64"
    if isinstance(value, float):
        return "FLOAT64"
    if isinstance(value, datetime):
        return "TIMESTAMP"
    if isinstance(value, date):
        return "DATE"
    return "STRING"
