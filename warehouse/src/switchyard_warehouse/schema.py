"""The raw tables, as the loader writes them: one schema for DuckDB and BigQuery alike.

Every file is normalized to these columns before it is loaded. A column an older file lacks
(the request log gained session and batch_id after it started) arrives as null, and a column
not listed here never reaches the warehouse. That is how text is kept out: an eval run's
results hold each answer and its reference, and a hand grade can hold a note, but none of
those columns is listed, so the warehouse holds ids, numbers and labels only.
"""

from __future__ import annotations

from dataclasses import dataclass

import pyarrow as pa

# What each column is, in Arrow terms; DuckDB and BigQuery types follow from it.
STRING, INT, FLOAT, BOOL, TIMESTAMP = (
    pa.string(),
    pa.int64(),
    pa.float64(),
    pa.bool_(),
    pa.timestamp("us"),  # UTC, without a zone, so a date is the same date everywhere
)


@dataclass(frozen=True)
class Table:
    name: str
    columns: tuple[tuple[str, pa.DataType], ...]

    @property
    def arrow(self) -> pa.Schema:
        return pa.schema(list(self.columns))

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.columns]


# Columns the loader adds to every row: which file it came from, and when it was loaded.
LOAD_COLUMNS = (("_file", STRING), ("_loaded_at", TIMESTAMP))

REQUESTS = Table(
    "requests",
    (
        ("request_id", STRING),
        ("ts", TIMESTAMP),
        ("key_id", STRING),
        ("team", STRING),
        ("task", STRING),
        ("session", STRING),
        ("route", STRING),
        ("provider", STRING),
        ("model", STRING),
        ("status", INT),
        ("outcome", STRING),
        ("stream", BOOL),
        ("input_tokens", INT),
        ("output_tokens", INT),
        ("usage_estimated", BOOL),
        ("cost_usd", FLOAT),
        ("latency_ms", FLOAT),
        ("ttft_ms", FLOAT),
        ("upstream_ms", FLOAT),
        ("overhead_ms", FLOAT),
        ("cache_hit", BOOL),
        ("fallbacks", INT),
        ("policy_version", STRING),
        ("prompt_hash", STRING),
        ("error_type", STRING),
        ("replica_id", STRING),
        ("batch_id", STRING),
        ("arm", STRING),
        ("policy", STRING),
        ("planned", STRING),
        ("shadow_policy", STRING),
        ("shadow_target", STRING),
        ("shadow_cost_usd", FLOAT),
        *LOAD_COLUMNS,
    ),
)

EVAL_RESULTS = Table(
    "eval_results",
    (
        ("run_id", STRING),
        ("suite", STRING),
        ("item_id", STRING),
        ("model", STRING),
        ("status", STRING),
        ("grader", STRING),
        ("score", FLOAT),
        ("passed", BOOL),
        ("judge_score", INT),
        ("cost_usd", FLOAT),
        ("judge_cost_usd", FLOAT),
        ("input_tokens", INT),
        ("output_tokens", INT),
        ("latency_ms", FLOAT),
        ("answered_by", STRING),
        ("error", STRING),
        ("judge_error", STRING),
        *LOAD_COLUMNS,
    ),
)

EVAL_RUNS = Table(
    "eval_runs",
    (
        ("run_id", STRING),
        ("suite", STRING),
        ("grader", STRING),
        ("judge_model", STRING),
        ("models", STRING),  # comma-separated, as the run named them
        ("cap_usd", FLOAT),
        ("spent_usd", FLOAT),
        ("stopped_at_cap", BOOL),
        ("not_run", INT),
        ("batch", BOOL),
        ("finished_at", TIMESTAMP),
        # A hash of the run's results and summary: a run done again under the same id is
        # loaded again in its place.
        ("_fingerprint", STRING),
        *LOAD_COLUMNS,
    ),
)

GRADES = Table(
    "grades",
    (
        ("suite", STRING),
        ("item_id", STRING),
        ("score", INT),
        ("graded_at", TIMESTAMP),
        ("line", INT),
        ("_fingerprint", STRING),
        *LOAD_COLUMNS,
    ),
)

TABLES = (REQUESTS, EVAL_RESULTS, EVAL_RUNS, GRADES)

DUCKDB_TYPES = {STRING: "VARCHAR", INT: "BIGINT", FLOAT: "DOUBLE", BOOL: "BOOLEAN"}
BIGQUERY_TYPES = {STRING: "STRING", INT: "INT64", FLOAT: "FLOAT64", BOOL: "BOOL"}


def duckdb_type(kind: pa.DataType) -> str:
    return "TIMESTAMP" if pa.types.is_timestamp(kind) else DUCKDB_TYPES[kind]


def bigquery_type(kind: pa.DataType) -> str:
    return "TIMESTAMP" if pa.types.is_timestamp(kind) else BIGQUERY_TYPES[kind]


def normalize(table: pa.Table, target: Table, extra: dict[str, object]) -> pa.Table:
    """The target's columns, in order and of its types: missing ones as nulls, the rest
    dropped. Timestamps become UTC without a zone. ``extra`` fills columns the source has
    no say in, such as the file a row came from."""
    rows = table.num_rows
    arrays = []
    for name, kind in target.columns:
        if name in extra:
            arrays.append(pa.array([extra[name]] * rows, type=kind))
        elif name in table.column_names:
            column = table.column(name)
            if pa.types.is_timestamp(kind) and pa.types.is_timestamp(column.type):
                if column.type.tz is not None:
                    column = column.cast(pa.timestamp("us", tz="UTC")).cast(pa.timestamp("us"))
            arrays.append(column.cast(kind))
        else:
            arrays.append(pa.nulls(rows, type=kind))
    return pa.Table.from_arrays(arrays, schema=target.arrow)
