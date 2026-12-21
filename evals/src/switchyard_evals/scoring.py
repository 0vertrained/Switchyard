"""Scoring routing policies offline, on a comparison's graded answers (Phase 5).

    switchyard-evals score-policies RUN --config CONFIG.yaml [--route ensemble] [--policy NAME]
                                    [--recorded-as provider/model]

A comparison (compare.py) leaves every model's answer to the same sampled prompts settled by the
panel, and what each answer cost. That is enough to ask what a routing policy would have done
without sending it any traffic. For each prompt, the policy picks a model, exactly as the gateway
would (the gateway's own code and config decide), and the pick's settled answer and cost are
its result. The report puts beside it:

- each model alone, as if the route sent every prompt to it;
- the best any router could do with these models: for each prompt, the cheapest answer that
  passed, or the best one when none did. The gap between it and the best single model is what a
  router could save; a policy is judged by how much of that gap it closes, at what score.

All of it is over the prompts every model has a settled answer for, so the rows compare like
with like. The recorded answers (what the route answered in production) cost nothing in the
comparison: their cost is what the ledger recorded for the request each was sampled from, when it
is given (evals.sh policies takes it from the warehouse), and otherwise estimated from the
answer's length and the prompt's size, at their price, and marked as estimated.
The samples keep no record of whether a request streamed or brought tools, so a policy sees
neither when scored here.
"""

from __future__ import annotations

import json
import statistics
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
from switchyard_gateway.config import GatewayConfig
from switchyard_gateway.policy import Features, choose, features_of
from switchyard_gateway.tokens import estimate_tokens

from .compare import compare, rule_note
from .graders import PASS_SCORE
from .suites import load_suite

BEST = "best possible"


@dataclass(frozen=True)
class Answers:
    """One model's settled answers: each item's score (1 to 5) and what the answer cost."""

    model: str
    scores: dict[str, int]
    costs: dict[str, float]
    estimated: bool = False  # costs worked out from lengths rather than counted


def _result(picks: dict[str, str], answers: dict[str, Answers], items: list[str]) -> dict[str, Any]:
    scores = [answers[picks[i]].scores[i] for i in items]
    costs = [answers[picks[i]].costs[i] for i in items]
    return {
        "score": statistics.fmean((s - 1) / 4 for s in scores) if scores else None,
        "pass": sum(s >= PASS_SCORE for s in scores) / len(scores) if scores else None,
        "cost_usd": sum(costs),
        "estimated": any(answers[picks[i]].estimated for i in items),
        "picks": dict(Counter(picks[i] for i in items).most_common()),
    }


def score(
    answers: list[Answers],
    features: dict[str, Features],
    config: GatewayConfig,
    route: str,
    policies: list[str],
) -> dict[str, Any]:
    by_model = {a.model: a for a in answers}
    items = sorted(set.intersection(*(set(a.scores) for a in answers)) & set(features))
    rows = []
    for a in answers:
        row = _result(dict.fromkeys(items, a.model), by_model, items)
        rows.append({"name": a.model, "kind": "model", **row})

    best = {}
    for item in items:
        passing = [a for a in answers if a.scores[item] >= PASS_SCORE]
        pool = passing or [
            a for a in answers if a.scores[item] == max(b.scores[item] for b in answers)
        ]
        best[item] = min(pool, key=lambda a: a.costs[item]).model
    rows.append({"name": BEST, "kind": "best", **_result(best, by_model, items)})

    own = config.routes[route].targets[0].ref
    for name in policies:
        policy = config.policies[name]
        picks = {
            i: (choose(policy, features[i]) or config.routes[route].targets[0]).ref for i in items
        }
        missing = sorted({p for p in picks.values() if p not in by_model})
        covered = [i for i in items if picks[i] in by_model]
        row = _result(picks, by_model, covered)
        rows.append(
            {
                "name": name,
                "kind": "policy",
                "covered": len(covered),
                "not_compared": missing,
                **row,
            }
        )
    return {"items": len(items), "route": route, "route_first": own, "rows": rows}


def recorded_answer_costs(
    items: list[Any],
    known: dict[str, float],
    counted: dict[str, dict[str, dict[str, Any]]],
    features: dict[str, Features],
    price: Any,
) -> dict[str, float]:
    """What each recorded answer cost: the ledger's figure where it is known, and otherwise an
    estimate, the prompt as the other models counted it and the answer by its length."""
    costs = {}
    for item in items:
        if item.id in known:
            costs[item.id] = known[item.id]
            continue
        prompts = [m[item.id]["input_tokens"] for m in counted.values() if item.id in m]
        tokens_in = statistics.median(prompts) if prompts else features[item.id].input_tokens
        tokens_out = estimate_tokens(len(item.answer))
        costs[item.id] = (
            tokens_in * price.input_per_mtok + tokens_out * price.output_per_mtok
        ) / 1_000_000
    return costs


def _recorded_model(suite_path: str, config: GatewayConfig) -> str | None:
    """The model a sampled suite's answers came from, as the config prices it, if one did."""
    if not suite_path.endswith(".jsonl"):
        return None
    names = {
        json.loads(line).get("model")
        for line in Path(suite_path).read_text().splitlines()
        if line.strip()
    }
    if len(names) != 1 or not next(iter(names)):
        return None
    (name,) = names
    found = [ref for ref in config.pricing if ref == name or ref.endswith(f"/{name}")]
    return found[0] if len(found) == 1 else None


@dataclass
class Gathered:
    """Every model's settled answers to one suite's prompts, from one comparison or several."""

    suite: str
    judges: list[str]
    answers: list[Answers]
    features: dict[str, Features]
    dispute_note: list[str]


def gather(
    root: Path,
    run_ids: list[str],
    config: GatewayConfig,
    *,
    recorded_as: str | None = None,
    disputes: str = "you",
    recorded_costs: dict[str, float] | None = None,
) -> Gathered:
    """The settled answers and costs of every model in the comparisons named, which must all be
    of the same suite: the recorded answers once, and each other model from its own run."""
    answers: dict[str, Answers] = {}
    suite_name, judges = "", []
    rows: dict[str, dict[str, Any]] = {}  # every model's row, once, for the dispute note
    features: dict[str, Features] = {}
    for run_id in run_ids:
        compared = compare(root, run_id, disputes)
        meta = json.loads((root / run_id / "compare.json").read_text())
        if suite_name and meta["suite"] != suite_name:
            raise ValueError(f"run {run_id} compares {meta['suite']}, not {suite_name}")
        if judges and compared["judges"] != judges:
            raise ValueError(f"run {run_id} was judged by others than the runs before it")
        suite_name, judges = meta["suite"], compared["judges"]
        suite = load_suite(meta["suite_path"])
        features = features or {
            i.id: features_of(i.task, i.messages, stream=False, tools=False) for i in suite.items
        }
        results = pq.read_table(root / run_id / "results.parquet").to_pylist()
        counted: dict[str, dict[str, dict[str, Any]]] = {}
        for r in results:
            if r["status"] == "answered":
                counted.setdefault(r["model"], {})[r["item_id"]] = r
        for row in compared["rows"]:
            rows.setdefault(row["model"], row)
        for row in compared["rows"]:
            if not row["settled"]:
                continue
            if row["model"] == "recorded":
                model = recorded_as or _recorded_model(meta["suite_path"], config)
                if model is None or model not in config.pricing or model in answers:
                    continue  # its cost cannot be worked out, or it is in already
                known = recorded_costs or {}
                costs = recorded_answer_costs(
                    suite.items, known, counted, features, config.pricing[model]
                )
                guessed = any(i not in known for i in row["settled"])
                answers[model] = Answers(model, row["settled"], costs, estimated=guessed)
            else:
                mine = counted.get(row["model"], {})
                costs = {i: float(r["cost_usd"] or 0.0) for i, r in mine.items()}
                answers[row["model"]] = Answers(row["model"], row["settled"], costs)
    if len(answers) < 2:
        raise ValueError("fewer than two models have settled answers to compare")
    note = rule_note(list(rows.values()), disputes)
    return Gathered(suite_name, judges, list(answers.values()), features, note)


def score_comparison(
    root: Path,
    run_id: str,
    config: GatewayConfig,
    *,
    route: str,
    policies: list[str] | None = None,
    recorded_as: str | None = None,
    disputes: str = "you",
    recorded_costs: dict[str, float] | None = None,
) -> dict[str, Any]:
    """run_id: one comparison, or several of the same suite, comma-separated."""
    if route not in config.routes:
        raise ValueError(f"the config has no route {route!r}")
    names = list(config.policies) if policies is None else policies
    unknown = [n for n in names if n not in config.policies]
    if unknown:
        raise ValueError(f"the config has no policy {unknown[0]!r}")
    got = gather(
        root,
        [r for r in run_id.split(",") if r],
        config,
        recorded_as=recorded_as,
        disputes=disputes,
        recorded_costs=recorded_costs,
    )
    result = score(got.answers, got.features, config, route, names)
    result.update(run_id=run_id, suite=got.suite, judges=got.judges, dispute_note=got.dispute_note)
    return result


def report(result: dict[str, Any]) -> str:
    a, b = (j.split("/", 1)[-1] for j in result["judges"])
    head = f"{'':42} {'score':>6} {'pass':>5} {'cost':>9} {'per prompt':>11}"
    n = result["items"]
    lines = [
        f"{result['suite']}: {n} prompts every model has a settled answer for, "
        f"graded by {a} and {b}.",
        f"Route {result['route']} tries {result['route_first']} first.",
        "",
        head,
        "-" * len(head),
    ]

    def line(label: str, row: dict[str, Any], count: int) -> str:
        cost = row["cost_usd"]
        each = cost / count if count else 0.0
        star = "*" if row["estimated"] else ""
        return (
            f"{label:42} {row['score']:>6.3f} {row['pass']:>5.0%} ${cost:>8.2f}{star}"
            f" ${each:>9.5f}{star}"
        )

    rows = result["rows"]
    lines.append("Each model alone")
    lines += [line(f"  {r['name']}", r, n) for r in rows if r["kind"] == "model"]
    policies = [r for r in rows if r["kind"] == "policy"]
    if policies:
        lines.append("Policies")
        for r in policies:
            lines.append(line(f"  {r['name']}", r, r["covered"]))
            mix = ", ".join(f"{m.split('/', 1)[-1]} {k}" for m, k in r["picks"].items())
            lines.append(f"    picks: {mix}")
            if r["not_compared"]:
                lines.append(
                    f"    {n - r['covered']} picks went to models not in the comparison "
                    f"({', '.join(r['not_compared'])}), so only {r['covered']} prompts are scored"
                )
    (best,) = [r for r in rows if r["kind"] == "best"]
    lines.append(line("The best possible router", best, n))
    mix = ", ".join(f"{m.split('/', 1)[-1]} {k}" for m, k in best["picks"].items())
    lines.append(f"    cheapest passing answer per prompt: {mix}")
    if any(r["estimated"] for r in rows):
        lines.append(
            "\n* includes recorded answers whose cost is estimated from their length, not the"
            " ledger's."
        )
    lines += result.get("dispute_note", [])
    return "\n".join(lines)
