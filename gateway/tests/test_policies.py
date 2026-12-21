"""Routing policies (Phase 5): rules, shadow mode, canaries and the guard that stops them."""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import pyarrow.parquet as pq
import pytest
from pydantic import ValidationError
from switchyard_gateway.config import GatewayConfig, PolicyConfig
from switchyard_gateway.policy import CANARY, STATIC, Canaries, Features, arm_draw, choose

from .conftest import ADMIN, BASE_CONFIG, Env, running_env

CHEAP = {
    "provider": "fake-b",
    "model": "fake-small",
}  # $0.50 in and $1 out, against fake-a's $1 and $2
DEAR = {"provider": "fake-a", "model": "fake-small"}


def features(task: str = "", tokens: int = 100, stream: bool = False, tools: bool = False):  # type: ignore[no-untyped-def]
    return Features(task=task, input_tokens=tokens, stream=stream, tools=tools)


def config(
    route: dict[str, Any] | None = None, policies: dict[str, Any] | None = None
) -> dict[str, Any]:
    data = copy.deepcopy(BASE_CONFIG)
    data["policies"] = policies or {
        "cheap-reviews": {"rules": [{"when": {"task": "ensemble.reviewer.*"}, "target": CHEAP}]}
    }
    data["routes"]["default"].update(route or {})
    return data


# ---- rules -----------------------------------------------------------------------------


def test_rules_are_tried_in_order_and_the_default_is_last() -> None:
    policy = PolicyConfig.model_validate(
        {
            "rules": [
                {"when": {"task": ["ensemble.qa.*", "ensemble.reviewer.*"]}, "target": CHEAP},
                {"when": {"max_input_tokens": 1000, "tools": False}, "target": DEAR},
            ],
            "default": {"provider": "fake-a", "model": "other"},
        }
    )
    assert choose(policy, features("ensemble.reviewer.review", 50_000)).ref == "fake-b/fake-small"
    assert choose(policy, features("ensemble.developer.change_set", 900)).ref == "fake-a/fake-small"
    assert choose(policy, features("ensemble.developer.change_set", 900, tools=True)).ref == (
        "fake-a/other"
    ), "tools: the second rule does not hold, so the default"
    assert choose(PolicyConfig(rules=[]), features()) is None, "no default: keep the route's own"


def test_a_policy_must_name_known_priced_models() -> None:
    with pytest.raises(ValidationError, match="unknown policy 'nope'"):
        GatewayConfig.model_validate(config({"shadow": "nope"}))
    unpriced = {"rules": [{"target": {"provider": "fake-b", "model": "fake-large"}}]}
    with pytest.raises(ValidationError, match="'fake-b/fake-large' has no price"):
        GatewayConfig.model_validate(config({"shadow": "p"}, {"p": unpriced}))
    unknown = {"rules": [{"target": {"provider": "fake-z", "model": "fake-small"}}]}
    with pytest.raises(ValidationError, match="unknown provider 'fake-z'"):
        GatewayConfig.model_validate(config({"shadow": "p"}, {"p": unknown}))
    with pytest.raises(ValidationError):
        GatewayConfig.model_validate(config({"canary": {"policy": "cheap-reviews", "share": 0}}))


def test_arms_are_drawn_per_unit_in_the_share_asked_for() -> None:
    assert arm_draw("default", "run:1") == arm_draw("default", "run:1")
    share = sum(arm_draw("default", f"req_{n}") < 0.1 for n in range(4000)) / 4000
    assert 0.08 < share < 0.12


# ---- the guard -------------------------------------------------------------------------


def _canaries(**guard: Any) -> Canaries:
    canary = {"policy": "cheap-reviews", "share": 0.5, "guard": {"min_requests": 5, **guard}}
    return Canaries(GatewayConfig.model_validate(config({"canary": canary})))


def _feed(canaries: Canaries, arm: str, n: int, **outcome: Any) -> dict[str, Any] | None:
    seen = None
    for _ in range(n):
        seen = canaries.observe("default", arm, **outcome) or seen
    return seen


@pytest.mark.parametrize(
    ("canary", "reason"),
    [
        ({"failed": True, "latency": 1.0, "cost": 0.01}, "errors: 100% against 0%"),
        ({"failed": False, "latency": 4.0, "cost": 0.01}, "latency: median 4.0 s against 1.0 s"),
        ({"failed": False, "latency": 1.0, "cost": 0.02}, "cost: $0.02000 a request against"),
    ],
)
def test_the_guard_switches_off_a_canary_that_does_worse(
    canary: dict[str, Any], reason: str
) -> None:
    canaries = _canaries()
    assert _feed(canaries, STATIC, 5, failed=False, latency=1.0, cost=0.01) is None
    assert _feed(canaries, CANARY, 4, **canary) is None, "not judged before min_requests"
    seen = _feed(canaries, CANARY, 1, **canary)
    assert seen is not None and seen["reason"].startswith(reason)
    assert not canaries.is_active("default")
    assert all(canaries.arm("default", f"req_{n}") == STATIC for n in range(50))


def test_the_guard_ignores_a_latency_ratio_on_fast_requests() -> None:
    canaries = _canaries()
    _feed(canaries, STATIC, 20, failed=False, latency=0.002, cost=0.01)
    assert _feed(canaries, CANARY, 20, failed=False, latency=0.009, cost=0.01) is None, (
        "four times slower, but by 7 ms: noise, not a reason to stop"
    )
    assert canaries.is_active("default")


def test_the_guard_leaves_a_canary_within_its_limits_and_resume_judges_afresh() -> None:
    canaries = _canaries()
    _feed(canaries, STATIC, 20, failed=False, latency=1.0, cost=0.010)
    assert _feed(canaries, CANARY, 20, failed=False, latency=1.4, cost=0.012) is None
    assert canaries.is_active("default")
    canaries.pause("default", "paused by admin")
    assert not canaries.is_active("default")
    canaries.resume("default")
    (status,) = canaries.status()
    assert status["active"] and status["canary"]["requests"] == 0 and status["reason"] == ""


# ---- through the gateway ----------------------------------------------------------------


def _logged(env: Env) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for path in env.gateway.request_log.directory.rglob("*.parquet"):
        for row in pq.read_table(path).to_pylist():
            rows[row["request_id"]] = row
    return rows


async def test_shadow_records_its_pick_and_changes_nothing(tmp_path) -> None:  # type: ignore[no-untyped-def]
    async with running_env(tmp_path, config=config({"shadow": "cheap-reviews"})) as env:
        key = await env.new_key()
        task = {"X-Switchyard-Task": "ensemble.reviewer.review"}
        review = await env.chat(key, headers=task)
        other = await env.chat(key, headers={"X-Switchyard-Task": "ensemble.developer.change_set"})
        direct = await env.chat(key, model="fake-b/fake-small")
        assert {r.headers["x-switchyard-provider"] for r in (review, other)} == {"fake-a"}
        assert "x-switchyard-arm" not in review.headers
        await env.flush()
        rows = _logged(env)

    shadowed = rows[review.headers["x-switchyard-request-id"]]
    assert shadowed["planned"] == "fake-a/fake-small" and shadowed["arm"] == ""
    assert shadowed["shadow_policy"] == "cheap-reviews"
    assert shadowed["shadow_target"] == "fake-b/fake-small"
    assert shadowed["shadow_cost_usd"] == pytest.approx(shadowed["cost_usd"] / 2), "half the price"
    kept = rows[other.headers["x-switchyard-request-id"]]
    assert kept["shadow_target"] == kept["planned"] == "fake-a/fake-small", "no rule: the route's"
    alone = rows[direct.headers["x-switchyard-request-id"]]
    assert alone["shadow_policy"] == "" and alone["planned"] == "fake-b/fake-small"
    assert alone["shadow_cost_usd"] is None


async def test_a_canary_tries_its_pick_first_with_the_route_behind_it(tmp_path) -> None:  # type: ignore[no-untyped-def]
    canary = {"policy": "cheap-reviews", "share": 1.0}
    async with running_env(tmp_path, config=config({"canary": canary})) as env:
        key = await env.new_key()
        task = {"X-Switchyard-Task": "ensemble.reviewer.review"}
        first = await env.chat(key, headers=task)
        assert first.headers["x-switchyard-arm"] == "canary"
        assert first.headers["x-switchyard-provider"] == "fake-b"
        await env.control("fake-b", mode="error", error_status=503)
        rescued = await env.chat(key, headers=task)
        assert rescued.status_code == 200
        assert rescued.headers["x-switchyard-provider"] == "fake-a", "the route behind the pick"
        assert rescued.headers["x-switchyard-fallbacks"] == "1"
        metrics = (await env.client.get("/metrics")).text
        await env.flush()
        rows = _logged(env)
    row = rows[first.headers["x-switchyard-request-id"]]
    assert row["arm"] == "canary" and row["policy"] == "cheap-reviews"
    assert row["planned"] == "fake-b/fake-small"
    assert (
        'switchyard_canary_requests_total{arm="canary",outcome="ok",route="default"} 2.0' in metrics
    )


async def test_a_session_stays_on_one_arm(tmp_path) -> None:  # type: ignore[no-untyped-def]
    canary = {"policy": "cheap-reviews", "share": 0.5}
    async with running_env(tmp_path, config=config({"canary": canary})) as env:
        key = await env.new_key()
        arms = set()
        for run in range(12):
            session = {"X-Switchyard-Session": f"run:{run}"}
            seen = {
                (await env.chat(key, headers=session)).headers["x-switchyard-arm"] for _ in range(3)
            }
            assert len(seen) == 1, "every request of a run on the same arm"
            arms |= seen
        assert arms == {"canary", "static"}


async def test_the_guard_switches_off_a_dearer_canary_and_an_admin_can_resume_it(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # The route tries the cheap model first; the canary's policy picks the dearer one.
    canary = {
        "policy": "dear",
        "share": 0.5,
        "guard": {"min_requests": 3, "window": 10, "max_cost_ratio": 1.25},
    }
    data = config({"canary": canary}, {"dear": {"rules": [{"target": DEAR}]}})
    data["routes"]["default"]["targets"] = [CHEAP, DEAR]
    async with running_env(tmp_path, config=data) as env:
        key = await env.new_key()
        for _ in range(200):
            await env.chat(key)
            if not env.gateway.canaries.is_active("default"):
                break
        assert not env.gateway.canaries.is_active("default")
        listing = (await env.client.get("/admin/canaries", headers=ADMIN)).json()["data"]
        assert listing[0]["reason"].startswith("cost:") and not listing[0]["active"]
        after = [(await env.chat(key)).headers["x-switchyard-arm"] for _ in range(10)]
        assert set(after) == {"static"}, "all traffic by the route's own targets again"
        await asyncio.sleep(0.05)  # the audit entry is written in the background
        audit = (await env.client.get("/admin/audit", headers=ADMIN)).json()["data"]
        assert audit[0]["action"] == "canary.switch_off" and audit[0]["actor"] == "gateway"

        resumed = await env.client.post("/admin/canaries/default/resume", headers=ADMIN)
        assert resumed.status_code == 200 and resumed.json()["active"]
        paused = await env.client.post("/admin/canaries/default/pause", headers=ADMIN)
        assert paused.json()["active"] is False and paused.json()["audited"]
        actions = [
            e["action"]
            for e in (await env.client.get("/admin/audit", headers=ADMIN)).json()["data"]
        ]
        assert actions[:2] == ["canary.pause", "canary.resume"]
        assert (
            await env.client.post("/admin/canaries/nope/pause", headers=ADMIN)
        ).status_code == 404
        assert (await env.client.get("/admin/canaries")).status_code == 401
        metrics = (await env.client.get("/metrics")).text
    assert 'switchyard_canary_active{route="default"} 0.0' in metrics
    assert 'switchyard_canary_switched_off_total{route="default"} 1.0' in metrics
