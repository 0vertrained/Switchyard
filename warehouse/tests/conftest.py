"""Fixture files written the way the gateway and the eval engine write theirs."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

# The gateway's request-log schema (gateway/src/switchyard_gateway/requestlog.py).
LOG_SCHEMA = pa.schema(
    [
        ("request_id", pa.string()),
        ("ts", pa.timestamp("us", tz="UTC")),
        ("key_id", pa.string()),
        ("team", pa.string()),
        ("task", pa.string()),
        ("session", pa.string()),
        ("route", pa.string()),
        ("provider", pa.string()),
        ("model", pa.string()),
        ("status", pa.int32()),
        ("outcome", pa.string()),
        ("stream", pa.bool_()),
        ("input_tokens", pa.int64()),
        ("output_tokens", pa.int64()),
        ("usage_estimated", pa.bool_()),
        ("cost_usd", pa.float64()),
        ("latency_ms", pa.float64()),
        ("ttft_ms", pa.float64()),
        ("upstream_ms", pa.float64()),
        ("overhead_ms", pa.float64()),
        ("cache_hit", pa.bool_()),
        ("fallbacks", pa.int32()),
        ("policy_version", pa.string()),
        ("prompt_hash", pa.string()),
        ("error_type", pa.string()),
        ("replica_id", pa.string()),
        ("batch_id", pa.string()),
        ("arm", pa.string()),
        ("policy", pa.string()),
        ("planned", pa.string()),
        ("shadow_policy", pa.string()),
        ("shadow_target", pa.string()),
        ("shadow_cost_usd", pa.float64()),
    ]
)
# The schema before Phase 5, for files written by an older gateway.
OLD_LOG_SCHEMA = pa.schema(
    [
        field
        for field in LOG_SCHEMA
        if field.name
        not in {"arm", "policy", "planned", "shadow_policy", "shadow_target", "shadow_cost_usd"}
    ]
)

# The eval engine's results schema (evals/src/switchyard_evals/report.py).
RESULTS_SCHEMA = pa.schema(
    [
        ("run_id", pa.string()),
        ("suite", pa.string()),
        ("item_id", pa.string()),
        ("model", pa.string()),
        ("status", pa.string()),
        ("answer", pa.string()),
        ("reference", pa.string()),
        ("grader", pa.string()),
        ("score", pa.float64()),
        ("passed", pa.bool_()),
        ("judge_score", pa.int64()),
        ("judge_reason", pa.string()),
        ("cost_usd", pa.float64()),
        ("judge_cost_usd", pa.float64()),
        ("input_tokens", pa.int64()),
        ("output_tokens", pa.int64()),
        ("latency_ms", pa.float64()),
        ("answered_by", pa.string()),
        ("error", pa.string()),
        ("judge_error", pa.string()),
    ]
)

DAY = datetime(2026, 12, 18, 21, 0, tzinfo=UTC)


def request(n: int, **overrides: object) -> dict:
    row = {
        "request_id": f"req-{n:03d}",
        "ts": DAY + timedelta(minutes=n),
        "key_id": "key-agents",
        "team": "ensemble",
        "task": "ensemble.coder",
        "session": "run-1",
        "route": "coder",
        "provider": "anthropic",
        "model": "claude-sonnet-5-5",
        "status": 200,
        "outcome": "ok",
        "stream": False,
        "input_tokens": 1000,
        "output_tokens": 200,
        "usage_estimated": False,
        "cost_usd": 0.006,
        "latency_ms": 1500.0 + n,
        "ttft_ms": None,
        "upstream_ms": 1480.0,
        "overhead_ms": 3.0,
        "cache_hit": False,
        "fallbacks": 0,
        "policy_version": "v1",
        "prompt_hash": f"hash-{n}",
        "error_type": None,
        "replica_id": "gateway-1",
        "batch_id": "",
        "arm": "",
        "policy": "",
        "planned": "anthropic/claude-sonnet-5-5",
        "shadow_policy": "",
        "shadow_target": "",
        "shadow_cost_usd": None,
    }
    row.update(overrides)
    return row


def write_log(root: Path, rows: list[dict], name: str, schema: pa.Schema = LOG_SCHEMA) -> Path:
    first = rows[0]["ts"]
    folder = root / f"date={first:%Y-%m-%d}" / f"hour={first:%H}"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"gateway-1-{name}.parquet"
    columns = {field.name: [row.get(field.name) for row in rows] for field in schema}
    pq.write_table(pa.Table.from_pydict(columns, schema=schema), path)
    return path


def result(item: str, model: str, **overrides: object) -> dict:
    row = {
        "run_id": "run-a",
        "suite": "ensemble-1",
        "item_id": item,
        "model": model,
        "status": "answered",
        "answer": "SECRET ANSWER TEXT",
        "reference": "SECRET REFERENCE TEXT",
        "grader": "judge",
        "score": 1.0,
        "passed": True,
        "judge_score": 5,
        "judge_reason": "SECRET JUDGE REASON",
        "cost_usd": 0.0,
        "judge_cost_usd": 0.01,
        "input_tokens": 0,
        "output_tokens": 0,
        "latency_ms": 0.0,
        "answered_by": "",
        "error": None,
        "judge_error": None,
    }
    row.update(overrides)
    return row


def write_run(evals: Path, run_id: str, judge: str, rows: list[dict], *, batch: bool = False):
    folder = evals / run_id
    folder.mkdir(parents=True, exist_ok=True)
    rows = [{**row, "run_id": run_id} for row in rows]
    columns = {field.name: [row.get(field.name) for row in rows] for field in RESULTS_SCHEMA}
    pq.write_table(pa.Table.from_pydict(columns, schema=RESULTS_SCHEMA), folder / "results.parquet")
    models = sorted({row["model"] for row in rows})
    summary = {
        "run_id": run_id,
        "suite": rows[0]["suite"],
        "grader": "judge",
        "judge_model": judge,
        "cap_usd": 20.0,
        "spent_usd": sum(row["judge_cost_usd"] for row in rows),
        "stopped_at_cap": False,
        "not_run": 0,
        "models": [{"model": m} for m in models],
        "spec": {"models": models, "batch": batch},
    }
    (folder / "summary.json").write_text(json.dumps(summary))
    return folder


def write_grades(evals: Path, suite: str, grades: list[tuple[str, int, str]]) -> Path:
    folder = evals / "grades"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{suite}.jsonl"
    lines = [
        json.dumps({"id": item, "score": score, "note": "SECRET NOTE", "graded_at": at})
        for item, score, at in grades
    ]
    path.write_text("\n".join(lines) + "\n")
    return path


@pytest.fixture
def folders(tmp_path: Path) -> tuple[Path, Path, Path]:
    logs, evals, db = tmp_path / "logs", tmp_path / "evals", tmp_path / "wh" / "test.duckdb"
    logs.mkdir()
    evals.mkdir()
    return logs, evals, db
