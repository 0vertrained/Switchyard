"""How far an LLM judge can be trusted: its scores beside a person's, on the same answers.

A judge is worth using where it agrees with careful human grading, and the numbers here say
how often it does:

    exact        the share of answers given the very same score, 1 to 5
    within one   the share where the two scores are at most a point apart
    pass/fail    the share where both say pass (4 or 5) or both say fail
    kappa        Cohen's kappa on pass/fail: agreement beyond what chance alone would give;
                 above 0.6 is usually read as substantial, above 0.8 as almost perfect
    bias         the judge's mean score minus the person's: above 0, the judge is kinder
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from .graders import PASS_SCORE


def read_grades(path: str | Path) -> dict[str, dict[str, Any]]:
    """A grades file: one JSON object a line; the latest grade for an item wins."""
    grades: dict[str, dict[str, Any]] = {}
    path = Path(path)
    if path.exists():
        for line in path.read_text().splitlines():
            if line.strip():
                grade = json.loads(line)
                grades[str(grade["id"])] = grade
    return grades


def hand_scores(grades: dict[str, dict[str, Any]]) -> dict[str, int]:
    """Each graded item's score, leaving out items the grader skipped as not judgeable."""
    return {i: int(g["score"]) for i, g in grades.items() if g.get("score") is not None}


def cohen_kappa(pairs: list[tuple[bool, bool]]) -> float | None:
    if not pairs:
        return None
    n = len(pairs)
    observed = sum(a == b for a, b in pairs) / n
    first = sum(a for a, _ in pairs) / n
    second = sum(b for _, b in pairs) / n
    expected = first * second + (1 - first) * (1 - second)
    if expected == 1:
        return 1.0 if observed == 1 else 0.0
    return (observed - expected) / (1 - expected)


def agreement(human: dict[str, int], judge: dict[str, int]) -> dict[str, Any]:
    both = sorted(set(human) & set(judge))
    if not both:
        return {"items": 0}
    pairs = [(human[i], judge[i]) for i in both]
    passes = [(h >= PASS_SCORE, j >= PASS_SCORE) for h, j in pairs]
    worst = sorted(both, key=lambda i: abs(human[i] - judge[i]), reverse=True)[:5]
    return {
        "items": len(both),
        "exact": sum(h == j for h, j in pairs) / len(pairs),
        "within_one": sum(abs(h - j) <= 1 for h, j in pairs) / len(pairs),
        "pass_fail": sum(a == b for a, b in passes) / len(passes),
        "kappa": cohen_kappa(passes),
        "bias": statistics.fmean(j - h for h, j in pairs),
        "furthest_apart": [
            {"id": i, "human": human[i], "judge": judge[i]} for i in worst if human[i] != judge[i]
        ],
    }


def judge_scores(results: str | Path, model: str = "recorded") -> dict[str, int]:
    rows = pq.read_table(results).to_pylist()
    return {
        r["item_id"]: int(r["judge_score"])
        for r in rows
        if r["model"] == model and r["judge_score"] is not None
    }


def report(result: dict[str, Any]) -> str:
    if not result["items"]:
        return "No item has both a human grade and a judge's score yet."
    kappa = "-" if result["kappa"] is None else f"{result['kappa']:.2f}"
    lines = [
        f"Items graded by both:  {result['items']}",
        f"Same score:            {result['exact']:.0%}",
        f"Within one point:      {result['within_one']:.0%}",
        f"Same pass or fail:     {result['pass_fail']:.0%}   (Cohen's kappa {kappa})",
        f"Judge minus human:     {result['bias']:+.2f} points on average",
    ]
    if result["furthest_apart"]:
        lines.append("\nFurthest apart (human, judge):")
        lines += [f"  {f['id']}: {f['human']}, {f['judge']}" for f in result["furthest_apart"]]
    return "\n".join(lines)
