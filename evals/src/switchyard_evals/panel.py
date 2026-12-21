"""Two judges instead of a hundred hand grades: a person grades only where the judges disagree.

    switchyard-evals panel SUITE [--runs RUN_A,RUN_B] [--grades GRADES.jsonl]
    switchyard-evals grade SUITE --disputed [--runs RUN_A,RUN_B]

Two judge-graded runs of the same suite, by different models, each give every answer a score from
1 to 5. Where they agree, their score stands and nobody needs to read the answer. Where they
disagree, the answer is disputed, and only those go to the grading page. A disputed answer is one
whose two scores are two or more points apart, or that one judge passes and the other fails.

Each answer is then settled one of three ways:

    by the judges   not disputed: the mean of the two scores
    by you          disputed, and you graded it: your score
    waiting         disputed, and not graded yet

How often the two judges agree is itself the check on them: two strong models from different
families or sizes that agree on most answers are unlikely to share the same blind spot. On the
disputed answers, your grades say which judge to believe when they part.
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any

from .agreement import agreement, judge_scores
from .graders import PASS_SCORE

# Two or more points apart is a real difference; one point is noise on a 1-to-5 scale, unless it
# crosses the pass line.
GAP = 2


def judge_runs(root: Path, suite: str) -> dict[str, str]:
    """The newest finished judge-graded run of a suite for each judge model: {model: run id}."""
    newest: dict[str, str] = {}
    for summary in root.glob(f"{suite}-*/summary.json"):
        data = json.loads(summary.read_text())
        if data.get("suite") != suite or data.get("grader") != "judge":
            continue
        model, run_id = data.get("judge_model") or "", data["run_id"]
        if model and run_id > newest.get(model, ""):  # run ids sort by their start time
            newest[model] = run_id
    return newest


def pick_runs(root: Path, suite: str, given: str | None = None) -> list[tuple[str, str]]:
    """The two runs to compare, as (judge model, run id): the ones named, or the newest run of
    each of the suite's two most recently used judges."""
    if given:
        runs = []
        for run_id in [r.strip() for r in given.split(",") if r.strip()]:
            path = root / run_id / "summary.json"
            if not path.exists():
                raise ValueError(f"no finished run {run_id}")
            runs.append((json.loads(path.read_text()).get("judge_model") or run_id, run_id))
    else:
        newest = judge_runs(root, suite)
        runs = sorted(newest.items(), key=lambda pair: pair[1], reverse=True)[:2]
    if len(runs) != 2:
        raise ValueError(
            f"two judge-graded runs of {suite} by different judges are needed, found {len(runs)}"
        )
    if runs[0][0] == runs[1][0]:
        raise ValueError(f"both runs were judged by {runs[0][0]}; use two different judges")
    return runs


def is_disputed(a: int, b: int, gap: int = GAP) -> bool:
    return abs(a - b) >= gap or (a >= PASS_SCORE) != (b >= PASS_SCORE)


def disputed(first: dict[str, int], second: dict[str, int], gap: int = GAP) -> list[str]:
    """Items both judges scored and disagree on, furthest apart first."""
    both = [i for i in first if i in second and is_disputed(first[i], second[i], gap)]
    return sorted(both, key=lambda i: (-abs(first[i] - second[i]), i))


# How a disputed item nobody has graded by hand is settled: "you", it waits for a person;
# "higher", the higher judge's score; "mean", the judges' mean. On the 22 disputes first graded
# by hand (Ensemble's answers, December 2026), the higher judge's score had the person's pass or
# fail 19 times and the mean twice: the person passed 19, the mean would have passed 1.
DISPUTE_RULES = ("you", "higher", "mean")


def settle(
    first: dict[str, int],
    second: dict[str, int],
    human: dict[str, int],
    gap: int = GAP,
    disputes: str = "you",
) -> dict[str, Any]:
    """Every item both judges scored, settled by the judges, by the person, by the dispute rule,
    or waiting. A hand grade always wins over the rule."""
    if disputes not in DISPUTE_RULES:
        raise ValueError(f"disputes are settled by one of {', '.join(DISPUTE_RULES)}")
    both = sorted(set(first) & set(second))
    by_judges: dict[str, float] = {}
    by_you: dict[str, int] = {}
    by_rule: dict[str, float] = {}
    waiting: list[str] = []
    sided = {"first": 0, "second": 0, "neither": 0}
    for i in both:
        a, b = first[i], second[i]
        if not is_disputed(a, b, gap):
            by_judges[i] = (a + b) / 2
        elif i in human:
            h = by_you[i] = human[i]
            if abs(h - a) < abs(h - b):
                sided["first"] += 1
            elif abs(h - b) < abs(h - a):
                sided["second"] += 1
            else:
                sided["neither"] += 1
        elif disputes == "higher":
            by_rule[i] = max(a, b)
        elif disputes == "mean":
            by_rule[i] = (a + b) / 2
        else:
            waiting.append(i)
    settled = list(by_judges.values()) + list(by_you.values()) + list(by_rule.values())
    return {
        "items": len(both),
        "by_judges": len(by_judges),
        "by_you": len(by_you),
        "by_rule": len(by_rule),
        "rule": disputes,
        "waiting": waiting,
        "sided": sided,
        "score": statistics.fmean((s - 1) / 4 for s in settled) if settled else None,
        "pass": sum(s >= PASS_SCORE for s in settled) / len(settled) if settled else None,
        "judges": agreement(first, second),
        # Each settled answer's score, 1 to 5, for comparing models item by item.
        "settled": {**by_judges, **by_you, **by_rule},
    }


def panel(
    root: Path,
    suite: str,
    human: dict[str, int],
    given: str | None = None,
    gap: int = GAP,
    disputes: str = "you",
) -> tuple[list[tuple[str, str]], dict[str, Any]]:
    runs = pick_runs(root, suite, given)
    first, second = (judge_scores(root / run_id / "results.parquet") for _, run_id in runs)
    return runs, settle(first, second, human, gap, disputes)


def disputed_ids(root: Path, suite: str, given: str | None = None, gap: int = GAP) -> list[str]:
    runs = pick_runs(root, suite, given)
    first, second = (judge_scores(root / run_id / "results.parquet") for _, run_id in runs)
    return disputed(first, second, gap)


def report(runs: list[tuple[str, str]], result: dict[str, Any]) -> str:
    if not result["items"]:
        return "No answer was scored by both judges."
    (a, _), (b, _) = runs
    judges = result["judges"]
    kappa = "-" if judges["kappa"] is None else f"{judges['kappa']:.2f}"
    disputes = result["items"] - result["by_judges"]
    lines = [
        f"Judges: {a} and {b}, on {result['items']} answers.",
        f"  Same score:         {judges['exact']:.0%}",
        f"  Within one point:   {judges['within_one']:.0%}",
        f"  Same pass or fail:  {judges['pass_fail']:.0%}   (Cohen's kappa {kappa})",
        f"  {b} minus {a}: {judges['bias']:+.2f} points on average",
        "",
        f"Settled by the judges:  {result['by_judges']}",
        f"Disputed:               {disputes}  (graded by you: {result['by_you']},"
        f" waiting: {len(result['waiting'])})",
    ]
    if result["by_you"]:
        sided = result["sided"]
        lines.append(
            f"On the disputes you graded, you were nearer {a} {sided['first']} times,"
            f" {b} {sided['second']} times, and between them {sided['neither']}."
        )
    if result["score"] is not None:
        settled = result["by_judges"] + result["by_you"]
        lines += [
            "",
            f"Settled answers: {settled}. Score {result['score']:.3f} (0 to 1),"
            f" {result['pass']:.0%} pass.",
        ]
    if result["waiting"]:
        lines.append(f"\n{len(result['waiting'])} disputed answers wait for your grade.")
    return "\n".join(lines)
