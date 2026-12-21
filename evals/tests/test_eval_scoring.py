"""Scoring routing policies offline, on numbers worked out by hand."""

from __future__ import annotations

import json

import pytest
from switchyard_evals import scoring
from switchyard_evals.scoring import Answers, score
from switchyard_gateway.config import GatewayConfig
from switchyard_gateway.policy import Features

CONFIG = GatewayConfig.model_validate(
    {
        "providers": {
            "p": {"kind": "openai", "base_url": "http://p/v1"},
            "q": {"kind": "openai", "base_url": "http://q/v1"},
        },
        "routes": {"r": {"targets": [{"provider": "p", "model": "cheap"}]}},
        "policies": {
            "by-role": {
                "rules": [
                    {"when": {"task": "x.review"}, "target": {"provider": "p", "model": "strong"}},
                    {
                        "when": {"max_input_tokens": 1000},
                        "target": {"provider": "p", "model": "mid"},
                    },
                ]
            },
            "elsewhere": {
                "rules": [{"when": {"task": "x.qa"}, "target": {"provider": "q", "model": "other"}}]
            },
        },
        "pricing": {
            ref: {"input_per_mtok": 1, "output_per_mtok": 1}
            for ref in ("p/cheap", "p/mid", "p/strong", "q/other")
        },
    }
)
ITEMS = "abcd"
ANSWERS = [
    Answers("p/cheap", dict(zip(ITEMS, [5, 2, 4, 1], strict=True)), dict.fromkeys(ITEMS, 0.001)),
    Answers("p/mid", dict(zip(ITEMS, [4, 4, 2, 1], strict=True)), dict.fromkeys(ITEMS, 0.01)),
    Answers("p/strong", dict(zip(ITEMS, [5, 5, 5, 2], strict=True)), dict.fromkeys(ITEMS, 0.1)),
]
FEATURES = {
    "a": Features("x.review", 100, False, False),
    "b": Features("x.dev", 100, False, False),
    "c": Features("x.dev", 50_000, False, False),
    "d": Features("x.qa", 100, False, False),
}


def _rows(policies: list[str]) -> dict[str, dict]:
    return {r["name"]: r for r in score(ANSWERS, FEATURES, CONFIG, "r", policies)["rows"]}


def test_each_model_alone_and_the_best_possible() -> None:
    rows = _rows([])
    assert rows["p/cheap"]["score"] == pytest.approx((1 + 0.25 + 0.75 + 0) / 4)
    assert rows["p/strong"]["pass"] == 0.75 and rows["p/strong"]["cost_usd"] == pytest.approx(0.4)
    best = rows[scoring.BEST]
    # a: cheap passes. b: cheap fails, mid is the cheapest pass. c: cheap passes.
    # d: nothing passes, so the best answer, strong's 2.
    assert best["picks"] == {"p/cheap": 2, "p/mid": 1, "p/strong": 1}
    assert best["score"] == pytest.approx((1 + 0.75 + 0.75 + 0.25) / 4) and best["pass"] == 0.75
    assert best["cost_usd"] == pytest.approx(0.112)


def test_a_policy_is_scored_on_its_picks_as_the_gateway_would_make_them() -> None:
    row = _rows(["by-role"])["by-role"]
    # a: review, strong (5). b: small, mid (4). c: large, no rule, the route's own: cheap (4).
    # d: small, mid (1).
    assert row["picks"] == {"p/mid": 2, "p/strong": 1, "p/cheap": 1}
    assert row["score"] == pytest.approx((1 + 0.75 + 0.75 + 0) / 4) and row["pass"] == 0.75
    assert row["cost_usd"] == pytest.approx(0.121) and row["covered"] == 4
    assert not row["not_compared"]


def test_picks_of_models_not_compared_are_left_out_and_said() -> None:
    row = _rows(["elsewhere"])["elsewhere"]
    assert row["not_compared"] == ["q/other"] and row["covered"] == 3
    assert row["picks"] == {"p/cheap": 3}
    text = scoring.report(
        {
            **score(ANSWERS, FEATURES, CONFIG, "r", ["by-role", "elsewhere"]),
            "suite": "s",
            "judges": ["a/judge-1", "a/judge-2"],
        }
    )
    assert "The best possible router" in text and "only 3 prompts are scored" in text


def test_only_prompts_every_model_has_settled_are_counted() -> None:
    partial = Answers("p/mid", {"a": 4, "b": 4}, {"a": 0.01, "b": 0.01})
    result = score([ANSWERS[0], partial], FEATURES, CONFIG, "r", [])
    assert result["items"] == 2


def test_the_recorded_answers_model_is_found_by_its_price(tmp_path) -> None:
    suite = tmp_path / "s.jsonl"
    suite.write_text("\n".join(json.dumps({"id": i, "model": "cheap"}) for i in "ab") + "\n")
    assert scoring._recorded_model(str(suite), CONFIG) == "p/cheap"
    suite.write_text(json.dumps({"id": "a", "model": "nothing-priced"}) + "\n")
    assert scoring._recorded_model(str(suite), CONFIG) is None


def test_recorded_answers_cost_what_the_ledger_says_or_an_estimate() -> None:
    from switchyard_evals.suites import Item

    items = [
        Item("a", [{"role": "user", "content": "x"}], answer="y" * 400),
        Item("b", [], answer="z" * 4000),
    ]
    counted = {"p/mid": {"a": {"input_tokens": 1000}, "b": {"input_tokens": 3000}}}
    feats = {"a": Features("", 1, False, False), "b": Features("", 1, False, False)}
    costs = scoring.recorded_answer_costs(
        items, {"a": 0.0123}, counted, feats, CONFIG.pricing["p/cheap"]
    )
    assert costs["a"] == 0.0123, "the ledger's figure where it has one"
    # b: 3,000 tokens in, as the other model counted the prompt, and 4,000 characters out, about
    # 1,000 tokens, at $1 a million each.
    assert costs["b"] == pytest.approx((3000 + 1000) / 1_000_000)
