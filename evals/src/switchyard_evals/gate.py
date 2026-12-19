"""A regression gate: does a run do worse than a baseline run of the same suite?

A change to a route, a prompt or a model should not quietly make answers worse. The gate sets a
new run beside a baseline, model by model, over the items both runs tried, and fails when:

    score      the mean score fell by more than --max-drop, and a paired bootstrap says the fall
               is real: the whole 95% interval of the per-item difference is below zero
    failures   the share of calls that failed rose by more than --max-failure-rise
    cost       the cost of the items both runs answered rose by more than --max-cost-rise,
               when a limit is set
    missing    a model in the baseline is not in the run

Comparing the same items pairs each item with itself, so the noise of which items happened to
be easy cancels out, and a small suite can still show a real drop. With fewer than --min-items
items in common, the gate says it cannot tell rather than passing or failing.

The two runs must use the same suite and grader: scores from different graders are not the same
measure.
"""

from __future__ import annotations

import json
import random
import shutil
import statistics
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

PASS, FAIL, UNSURE = "pass", "fail", "inconclusive"
# What `switchyard-evals gate` exits with, so CI and scripts can tell the three apart.
EXIT_CODES = {PASS: 0, FAIL: 1, UNSURE: 3}


class GateError(ValueError):
    """The runs cannot be compared, such as two different suites."""


@dataclass
class Limits:
    max_drop: float = 0.05
    max_failure_rise: float = 0.05
    max_cost_rise: float | None = None
    min_items: int = 10


def read_rows(path: str | Path) -> list[dict[str, Any]]:
    return pq.read_table(path).to_pylist()


def _score(row: dict[str, Any]) -> float:
    # As in the summary: a failed call scores 0.
    return row["score"] if row["score"] is not None else 0.0


def paired_interval(diffs: list[float], draws: int = 2000) -> tuple[float, float]:
    """A 95% bootstrap interval for the mean of per-item differences."""
    if len(diffs) < 2:
        return (diffs[0], diffs[0]) if diffs else (0.0, 0.0)
    rng = random.Random(0)  # noqa: S311 - resampling, not secrets; seeded so gates repeat
    means = sorted(statistics.fmean(rng.choices(diffs, k=len(diffs))) for _ in range(draws))
    return means[int(0.025 * draws)], means[int(0.975 * draws) - 1]


def _one_value(rows: list[dict[str, Any]], column: str) -> str:
    values = {r[column] for r in rows}
    return values.pop() if len(values) == 1 else ""


def _model(
    model: str, base: list[dict[str, Any]], new: list[dict[str, Any]], limits: Limits
) -> dict[str, Any]:
    result: dict[str, Any] = {"model": model, "verdict": PASS, "reasons": []}
    if not new:
        result.update(verdict=FAIL, reasons=["it is in the baseline but not in this run"])
        return result
    base_tried = {r["item_id"]: r for r in base if r["status"] != "not_run"}
    new_tried = {r["item_id"]: r for r in new if r["status"] != "not_run"}
    shared = sorted(set(base_tried) & set(new_tried))
    result["items"] = len(shared)
    if len(shared) < limits.min_items:
        result.update(
            verdict=UNSURE,
            reasons=[f"only {len(shared)} items in common, fewer than {limits.min_items}"],
        )
        return result

    before = [_score(base_tried[i]) for i in shared]
    after = [_score(new_tried[i]) for i in shared]
    diffs = [a - b for a, b in zip(after, before, strict=True)]
    low, high = paired_interval(diffs)
    change = statistics.fmean(diffs)
    result.update(
        baseline_score=statistics.fmean(before),
        score=statistics.fmean(after),
        change=change,
        change_ci95=[low, high],
    )
    if change < -limits.max_drop and high < 0:
        result["reasons"].append(
            f"its score fell by {-change:.3f}, more than {limits.max_drop:.3f} "
            f"(95% interval {low:+.3f} to {high:+.3f})"
        )

    failed_before = sum(base_tried[i]["status"] == "failed" for i in shared) / len(shared)
    failed_after = sum(new_tried[i]["status"] == "failed" for i in shared) / len(shared)
    result.update(baseline_failed=failed_before, failed=failed_after)
    if failed_after - failed_before > limits.max_failure_rise:
        result["reasons"].append(
            f"its failed calls rose from {failed_before:.0%} to {failed_after:.0%}"
        )

    # Cost over the items both answered, so a call that failed for free does not look cheap.
    answered = [
        i
        for i in shared
        if base_tried[i]["status"] == "answered" and new_tried[i]["status"] == "answered"
    ]
    cost_before = sum(base_tried[i]["cost_usd"] or 0.0 for i in answered)
    cost_after = sum(new_tried[i]["cost_usd"] or 0.0 for i in answered)
    result.update(baseline_cost_usd=cost_before, cost_usd=cost_after)
    if limits.max_cost_rise is not None and cost_before > 0:
        rise = cost_after / cost_before - 1
        result["cost_rise"] = rise
        if rise > limits.max_cost_rise:
            result["reasons"].append(
                f"its cost rose by {rise:.0%}, more than {limits.max_cost_rise:.0%}"
            )

    if result["reasons"]:
        result["verdict"] = FAIL
    elif low > 0:
        result["improved"] = True
    return result


def compare(
    baseline: list[dict[str, Any]],
    run: list[dict[str, Any]],
    limits: Limits | None = None,
    models: list[str] | None = None,
) -> dict[str, Any]:
    """Set a run beside a baseline, model by model. The verdict is fail if any model regressed
    or is missing, inconclusive if none did but one had too few items, and pass otherwise."""
    limits = limits or Limits()
    if not baseline or not run:
        raise GateError("a run with no results cannot be compared")
    for column, what in (("suite", "suite"), ("grader", "grader")):
        before, after = _one_value(baseline, column), _one_value(run, column)
        if before != after:
            raise GateError(
                f"the baseline's {what} is {before or 'mixed'} and this run's is "
                f"{after or 'mixed'}: their scores are not the same measure"
            )
    names = models or sorted({r["model"] for r in baseline})
    results = [
        _model(
            name,
            [r for r in baseline if r["model"] == name],
            [r for r in run if r["model"] == name],
            limits,
        )
        for name in names
    ]
    verdicts = {r["verdict"] for r in results}
    verdict = FAIL if FAIL in verdicts else UNSURE if UNSURE in verdicts else PASS
    return {
        "verdict": verdict,
        "suite": _one_value(run, "suite"),
        "grader": _one_value(run, "grader"),
        "baseline_run": _one_value(baseline, "run_id"),
        "run": _one_value(run, "run_id"),
        "limits": asdict(limits),
        "models": results,
    }


def report(result: dict[str, Any]) -> str:
    head = f"{'model':34} {'items':>5} {'before':>7} {'after':>7} {'change':>8}  verdict"
    lines = [
        f"Run {result['run']} against baseline {result['baseline_run']} "
        f"({result['suite']}, graded {result['grader']}).",
        "",
        head,
        "-" * len(head),
    ]
    for m in result["models"]:
        if "score" in m:
            numbers = f"{m['baseline_score']:>7.3f} {m['score']:>7.3f} {m['change']:>+8.3f}"
        else:
            numbers = f"{'-':>7} {'-':>7} {'-':>8}"
        verdict = m["verdict"] + (" (better)" if m.get("improved") else "")
        lines.append(f"{m['model']:34} {m.get('items', 0):>5} {numbers}  {verdict}")
    reasons = [(m["model"], why) for m in result["models"] for why in m["reasons"]]
    if reasons:
        lines.append("")
        lines += [f"{model}: {why}." for model, why in reasons]
    said = {
        PASS: "The gate passed: no model did worse than the baseline.",
        FAIL: "The gate failed.",
        UNSURE: "The gate cannot tell: too few items in common. Run more of the suite.",
    }
    lines.append("\n" + said[result["verdict"]])
    return "\n".join(lines)


# Baselines: one per suite and grader, copied from a finished run so that later runs of the
# same suite can be gated against it even after the run's own folder is cleared away.


def baseline_path(root: Path, suite: str, grader: str) -> Path:
    return root / "baselines" / f"{suite}.{grader}.parquet"


def save_baseline(root: Path, run_folder: Path) -> Path:
    results = run_folder / "results.parquet"
    if not results.exists():
        raise GateError(f"no results at {results}: the run has not finished, or is elsewhere")
    rows = read_rows(results)
    suite, grader = _one_value(rows, "suite"), _one_value(rows, "grader")
    if not suite or not grader:
        raise GateError("the run mixes suites or graders, so it cannot be a baseline")
    target = baseline_path(root, suite, grader)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(results, target)
    note = {
        "run_id": _one_value(rows, "run_id"),
        "suite": suite,
        "grader": grader,
        "models": sorted({r["model"] for r in rows}),
        "saved_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    target.with_suffix(".json").write_text(json.dumps(note, indent=2) + "\n")
    return target
