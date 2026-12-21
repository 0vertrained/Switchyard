"""Fitting a routing policy to graded answers, on numbers worked out by hand."""

from __future__ import annotations

import pytest
import yaml
from switchyard_evals import learn
from switchyard_evals.scoring import Answers
from switchyard_gateway.config import PolicyConfig
from switchyard_gateway.policy import Features, choose

# Role a: 40 prompts every model passes. Role b: 10 prompts cheap fails, mid passes 9, strong all.
A = [f"a{n}" for n in range(40)]
B = [f"b{n}" for n in range(10)]
ITEMS = A + B
FEATURES = {i: Features("x.a" if i in A else "x.b", 1000, False, False) for i in ITEMS}


def answers(name: str, passes: set[str], cost: float) -> Answers:
    return Answers(name, {i: 5 if i in passes else 2 for i in ITEMS}, dict.fromkeys(ITEMS, cost))


CHEAP = answers("p/cheap", set(A), 0.001)
MID = answers("p/mid", set(A) | set(B[:9]), 0.01)
STRONG = answers("p/strong", set(ITEMS), 0.1)
MODELS = [CHEAP, MID, STRONG]


def test_each_role_goes_to_its_cheapest_model_near_the_best() -> None:
    default, by_role = learn.fit(MODELS, FEATURES, ITEMS, tolerance=0.05)
    # Over all prompts mid passes 98%, within 5 points of strong's 100%, and costs less.
    assert default == "p/mid"
    # Role a: cheap passes all 40, pulled toward its 80% overall: 98%, close enough.
    # Role b: mid's 9 of 10, pulled toward its 98%: 92%, not within 5 points of strong.
    assert by_role == {"x.a": "p/cheap", "x.b": "p/strong"}


def test_a_role_seen_a_few_times_does_not_move_the_policy_on_its_own() -> None:
    few = A[:3] + B
    _, by_role = learn.fit(MODELS, FEATURES, few, tolerance=0.05)
    assert by_role.get("x.a") != "p/cheap", "three prompts are too few to trust cheap with"


def test_it_is_checked_on_prompts_it_did_not_learn_from() -> None:
    checked = learn.cross_validate(MODELS, FEATURES, ITEMS, tolerance=0.05)
    # Left out, b9 (the one role-b prompt mid fails) is routed by a policy that saw mid pass the
    # other nine, so it goes to mid and fails: the check is honest about what the fit cannot see.
    assert checked["picks"] == {"p/cheap": 40, "p/strong": 9, "p/mid": 1}
    assert checked["pass"] == pytest.approx(49 / 50)
    assert checked["cost_usd"] == pytest.approx(40 * 0.001 + 9 * 0.1 + 0.01)  # strong alone: 5.00


def test_a_wider_tolerance_trades_passes_for_cost() -> None:
    _, by_role = learn.fit(MODELS, FEATURES, ITEMS, tolerance=0.10)
    assert by_role.get("x.b", "p/mid") == "p/mid", "mid's 92% is within 10 points of 100%"


def test_the_policy_is_written_as_rules_the_gateway_runs() -> None:
    text = learn.policy_yaml("learned", "p/mid", {"x.a": "p/cheap", "x.b": "p/strong"})
    policy = PolicyConfig.model_validate(yaml.safe_load(text)["policies"]["learned"])
    assert choose(policy, FEATURES["a1"]).ref == "p/cheap"
    assert choose(policy, FEATURES["b1"]).ref == "p/strong"
    assert choose(policy, Features("x.unseen", 10, False, False)).ref == "p/mid"
