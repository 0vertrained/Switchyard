"""Fitting a routing policy to graded comparisons (Phase 5).

    switchyard-evals learn-policy RUN[,RUN...] --config CONFIG.yaml [--route ensemble]
                                  [--tolerance 0.05] [--models a,b] [--disputes higher]
                                  [--recorded-costs FILE] [--name learned] [--write FILE]

The comparisons say, for each sampled prompt, how every model's answer was graded and what it cost.
The policy learned from them picks a model per agent role (the request's task tag): the cheapest
model whose pass rate on that role is within `tolerance` of the best model's there. A role's pass
rates are pulled toward the model's rate over all roles, in proportion to how few prompts the role
has, so a role seen three times cannot talk the policy into a model on its own. Roles it has not
seen, and roles whose pick is the same as the rest, go to the policy's default, picked the same way
over every prompt.

How well it routes is checked on prompts it did not learn from: each prompt in turn is left out,
a policy is fitted to the others, and its pick for the one left out is scored (leave-one-out
cross-validation). The policy fitted to every prompt is reported too, but it has seen the answers
it is scored on, so it reads better than it would do on new traffic.

The policy is written as rules for the gateway's config (docs/router.md): one rule per role whose
pick is not the default, and the default last. Run it in shadow first.
"""

from __future__ import annotations

import statistics
from collections import Counter
from pathlib import Path
from typing import Any

import yaml
from switchyard_gateway.config import GatewayConfig, PolicyConfig
from switchyard_gateway.policy import Features

from .graders import PASS_SCORE
from .scoring import BEST, Answers, gather, score

# How many prompts' worth of the overall rate a role's own rate is pulled toward.
PRIOR = 4.0


def _passed(answers: Answers, item: str) -> bool:
    return answers.scores[item] >= PASS_SCORE


def _choose(
    models: list[Answers], items: list[str], overall: dict[str, float], tolerance: float
) -> str:
    """The cheapest model whose pulled pass rate on these items is near the best one's."""
    n = len(items)
    rates = {
        m.model: (sum(_passed(m, i) for i in items) + PRIOR * overall[m.model]) / (n + PRIOR)
        for m in models
    }
    cost = {m.model: statistics.fmean(m.costs[i] for i in items) if items else 0.0 for m in models}
    best = max(rates.values())
    good = [m for m in rates if rates[m] >= best - tolerance - 1e-12]
    return min(good, key=lambda m: (cost[m], -rates[m]))


def fit(
    models: list[Answers], features: dict[str, Features], items: list[str], tolerance: float
) -> tuple[str, dict[str, str]]:
    """The default pick and each role's pick, from these items."""
    overall = {m.model: sum(_passed(m, i) for i in items) / len(items) for m in models}
    default = _choose(models, items, {m: overall[m] for m in overall}, tolerance)
    by_role: dict[str, list[str]] = {}
    for i in items:
        by_role.setdefault(features[i].task, []).append(i)
    picks = {role: _choose(models, its, overall, tolerance) for role, its in by_role.items()}
    return default, {role: model for role, model in picks.items() if model != default}


def _pick(default: str, by_role: dict[str, str], role: str) -> str:
    return by_role.get(role, default)


def _outcome(picks: dict[str, str], models: dict[str, Answers], items: list[str]) -> dict[str, Any]:
    scores = [models[picks[i]].scores[i] for i in items]
    return {
        "score": statistics.fmean((s - 1) / 4 for s in scores),
        "pass": sum(s >= PASS_SCORE for s in scores) / len(scores),
        "cost_usd": sum(models[picks[i]].costs[i] for i in items),
        "picks": dict(Counter(picks[i] for i in items).most_common()),
    }


def cross_validate(
    models: list[Answers], features: dict[str, Features], items: list[str], tolerance: float
) -> dict[str, Any]:
    """Each item routed by a policy fitted without it."""
    by_model = {m.model: m for m in models}
    picks = {}
    for i in items:
        rest = [j for j in items if j != i]
        default, by_role = fit(models, features, rest, tolerance)
        picks[i] = _pick(default, by_role, features[i].task)
    return _outcome(picks, by_model, items)


def policy_yaml(name: str, default: str, by_role: dict[str, str]) -> str:
    def target(ref: str) -> dict[str, str]:
        provider, _, model = ref.partition("/")
        return {"provider": provider, "model": model}

    rules = [
        {"when": {"task": [role]}, "target": target(model)}
        for role, model in sorted(by_role.items())
    ]
    return yaml.safe_dump(
        {"policies": {name: {"rules": rules, "default": target(default)}}}, sort_keys=False
    )


def learn_from(
    root: Path,
    run_ids: list[str],
    config: GatewayConfig,
    *,
    route: str,
    name: str = "learned",
    tolerance: float = 0.05,
    models: list[str] | None = None,
    disputes: str = "you",
    recorded_costs: dict[str, float] | None = None,
) -> dict[str, Any]:
    if route not in config.routes:
        raise ValueError(f"the config has no route {route!r}")
    got = gather(root, run_ids, config, disputes=disputes, recorded_costs=recorded_costs)
    pool = [a for a in got.answers if models is None or a.model in models]
    unpriced = [a.model for a in pool if a.model not in config.pricing]
    if unpriced:
        raise ValueError(f"{unpriced[0]} has no price in the config, so a policy cannot pick it")
    if len(pool) < 2:
        raise ValueError("a policy needs at least two models to pick from")
    items = sorted(set.intersection(*(set(a.scores) for a in pool)) & set(got.features))
    default, by_role = fit(pool, got.features, items, tolerance)
    text = policy_yaml(name, default, by_role)
    fitted = PolicyConfig.model_validate(yaml.safe_load(text)["policies"][name])

    # Each model alone and the best possible, with the policy fitted to all, scored as the
    # gateway would route: the same rows the policy scorer gives.
    scratch = config.model_copy(deep=True)
    scratch.policies = {**config.policies, name: fitted}
    scored = score(pool, got.features, scratch, route, [name])
    rows = [r for r in scored["rows"] if r["kind"] in ("model", "best")]
    in_sample = next(r for r in scored["rows"] if r["name"] == name)
    checked = cross_validate(pool, got.features, items, tolerance)
    return {
        "suite": got.suite,
        "judges": got.judges,
        "items": len(items),
        "tolerance": tolerance,
        "rows": rows,
        "cross_validated": checked,
        "in_sample": in_sample,
        "default": default,
        "by_role": by_role,
        "name": name,
        "yaml": text,
        "dispute_note": got.dispute_note,
        "estimated": any(a.estimated for a in pool),
    }


def report(result: dict[str, Any]) -> str:
    n = result["items"]
    a, b = (j.split("/", 1)[-1] for j in result["judges"])
    head = f"{'':44} {'score':>6} {'pass':>5} {'cost':>9} {'per prompt':>11}"
    lines = [
        f"{result['suite']}: {n} prompts every model has a settled answer for, "
        f"graded by {a} and {b}.",
        f"A role goes to its cheapest model within {result['tolerance']:.0%} "
        "of the best pass rate there.",
        "",
        head,
        "-" * len(head),
    ]

    def line(label: str, row: dict[str, Any]) -> str:
        return (
            f"{label:44} {row['score']:>6.3f} {row['pass']:>5.0%} ${row['cost_usd']:>8.2f}"
            f" ${row['cost_usd'] / n:>9.5f}"
        )

    lines.append("Each model alone")
    lines += [line(f"  {r['name']}", r) for r in result["rows"] if r["kind"] == "model"]
    lines.append(line("The learned policy, on prompts it did not see", result["cross_validated"]))
    mix = ", ".join(
        f"{m.split('/', 1)[-1]} {k}" for m, k in result["cross_validated"]["picks"].items()
    )
    lines.append(f"    picks: {mix}")
    lines.append(line("  the same, fitted to every prompt (optimistic)", result["in_sample"]))
    (best,) = [r for r in result["rows"] if r["name"] == BEST]
    lines.append(line("The best possible router", best))
    lines += ["", f"The policy, fitted to every prompt (default {result['default']}):", ""]
    lines += ["  " + ln for ln in result["yaml"].splitlines()]
    if result["estimated"]:
        lines.append(
            "\nSome recorded answers' costs are estimated from their length, not the ledger's."
        )
    lines += result["dispute_note"]
    return "\n".join(lines)
