"""A run's results as Parquet, and its summary: score, pass rate, cost and latency per model.

A failed call scores 0, since a model that errors is worse than one that answers wrongly.
Items the run never got to, because the cap was reached, are left out. The interval around
each mean score is a 95% bootstrap interval, so two models whose intervals overlap may not
really differ.
"""

from __future__ import annotations

import random
import statistics
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

SCHEMA = pa.schema(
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


def write_results(rows: list[dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=SCHEMA), path)


def _interval(scores: list[float], draws: int = 2000) -> tuple[float, float]:
    if len(scores) < 2:
        return (scores[0], scores[0]) if scores else (0.0, 0.0)
    rng = random.Random(0)  # noqa: S311 - resampling, not secrets; seeded so results repeat
    means = sorted(statistics.fmean(rng.choices(scores, k=len(scores))) for _ in range(draws))
    return means[int(0.025 * draws)], means[int(0.975 * draws) - 1]


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * q
    low, high = int(position), min(int(position) + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def summarize(rows: list[dict[str, Any]], spec: Any, done: Any) -> dict[str, Any]:
    models = []
    for model in spec.models:
        mine = [r for r in rows if r["model"] == model]
        tried = [r for r in mine if r["status"] != "not_run"]
        # An answer the judge could not grade (its budget spent, an outage) says nothing about the
        # answer: it is left out of the score and counted apart, not scored as a failure.
        unjudged = [
            r
            for r in tried
            if r["grader"] == "judge" and r["status"] == "answered" and r.get("judge_score") is None
        ]
        tried = [r for r in tried if r not in unjudged]
        if spec.grader == "none":
            tried = []  # answered, not graded: no score to give
        scores = [r["score"] if r["score"] is not None else 0.0 for r in tried]
        latencies = [
            r["latency_ms"]
            for r in (mine if spec.grader == "none" else tried)
            if r["latency_ms"] is not None
        ]
        low, high = _interval(scores)
        models.append(
            {
                "model": model,
                "items": len(mine),
                "answered": sum(r["status"] == "answered" for r in mine),
                "failed": sum(r["status"] == "failed" for r in mine),
                "not_run": sum(r["status"] == "not_run" for r in mine),
                "mean_score": statistics.fmean(scores) if scores else None,
                "ci95": [low, high] if scores else None,
                "pass_rate": (sum(r["passed"] for r in tried) / len(tried)) if tried else None,
                "cost_usd": sum(r["cost_usd"] for r in mine),
                "judge_cost_usd": sum(r["judge_cost_usd"] for r in mine),
                "p50_latency_ms": _percentile(latencies, 0.5),
                "p95_latency_ms": _percentile(latencies, 0.95),
                "output_tokens": sum(r["output_tokens"] for r in mine),
                "first_error": next((r["error"] for r in mine if r["error"]), ""),
                "unjudged": len(unjudged),
                "first_judge_error": next(
                    (r.get("judge_error") for r in unjudged if r.get("judge_error")), ""
                ),
            }
        )
    return {
        "run_id": spec.run_id,
        "suite": Path(spec.suite_path).stem,
        "grader": spec.grader,
        "judge_model": spec.judge_model,
        "cap_usd": spec.cap_usd,
        "spent_usd": done.spent_usd,
        "stopped_at_cap": done.stopped_at_cap,
        "not_run": done.not_run,
        "models": models,
        "spec": asdict(spec),
    }


def table(summary: dict[str, Any]) -> str:
    head = (
        f"{'model':34} {'score':>6} {'95% interval':>15} {'pass':>6} "
        f"{'done':>9} {'cost':>9} {'p50 s':>6}"
    )
    lines = [head, "-" * len(head)]
    for m in summary["models"]:
        score = "-" if m["mean_score"] is None else f"{m['mean_score']:.3f}"
        interval = "-" if not m["ci95"] else f"{m['ci95'][0]:.2f} to {m['ci95'][1]:.2f}"
        passed = "-" if m["pass_rate"] is None else f"{m['pass_rate']:.0%}"
        done = f"{m['answered']}/{m['items']}"
        cost = f"${m['cost_usd'] + m['judge_cost_usd']:.4f}"
        p50 = "-" if m["p50_latency_ms"] is None else f"{m['p50_latency_ms'] / 1000:.1f}"
        lines.append(
            f"{m['model']:34} {score:>6} {interval:>15} {passed:>6} {done:>9} {cost:>9} {p50:>6}"
        )
    for m in summary["models"]:
        if m["failed"]:
            lines.append(f"\n{m['model']}: {m['failed']} calls failed, such as: {m['first_error']}")
        if m.get("unjudged"):
            lines.append(
                f"\n{m['model']}: {m['unjudged']} answers not judged, left out of the score,"
                f" such as: {m['first_judge_error'] or 'no reason given'}. Run it again with the"
                " same --run-id to judge only those."
            )
    cap = " (stopped at the cap)" if summary["stopped_at_cap"] else ""
    lines.append(
        f"\nSpent ${summary['spent_usd']:.4f} of a ${summary['cap_usd']:.2f} cap{cap}; "
        f"{summary['not_run']} calls not made."
    )
    return "\n".join(lines)
