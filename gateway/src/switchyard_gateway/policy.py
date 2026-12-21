"""Routing policies, in shadow and as canaries (Phase 5).

A policy picks the model a request should try first, from what is known before anything is
sent: its task tag, the size of its prompt, whether it streams and whether it brings tools. A
route can run a policy two ways, and both at once:

- In shadow, the policy is asked on every request and its pick is recorded beside what the
  route did, with what the pick would have cost. Nothing about the request changes.
- As a canary, a share of the route's traffic tries the policy's pick first, with the route's
  own targets behind it as the fallback. A guard compares that share with the rest of the
  route and switches the canary off when it does worse.

The first policies are rules. A learned policy replaces the rules later, and plugs into the
same shadow and canary, so it is watched the same way before it is trusted.
"""

from __future__ import annotations

import hashlib
import logging
import statistics
import time
from collections import deque
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any

from .config import CanaryConfig, Condition, GatewayConfig, PolicyConfig, Target
from .tokens import content_chars, estimate_tokens

log = logging.getLogger(__name__)

STATIC, CANARY = "static", "canary"


@dataclass(frozen=True, slots=True)
class Features:
    """What a policy may know about a request."""

    task: str
    input_tokens: int
    stream: bool
    tools: bool


def features_of(task: str, messages: list[dict[str, Any]], stream: bool, tools: bool) -> Features:
    """A request's features, sized as the gateway sizes them before sending it anywhere."""
    return Features(task, estimate_tokens(content_chars(messages)), stream, tools)


def matches(condition: Condition, features: Features) -> bool:
    if condition.task is not None and not any(
        fnmatchcase(features.task, pattern) for pattern in condition.task
    ):
        return False
    if (
        condition.min_input_tokens is not None
        and features.input_tokens < condition.min_input_tokens
    ):
        return False
    if (
        condition.max_input_tokens is not None
        and features.input_tokens > condition.max_input_tokens
    ):
        return False
    if condition.stream is not None and features.stream != condition.stream:
        return False
    return not (condition.tools is not None and features.tools != condition.tools)


def choose(policy: PolicyConfig, features: Features) -> Target | None:
    """The policy's pick, or None to keep the route's own first target."""
    for rule in policy.rules:
        if matches(rule.when, features):
            return rule.target
    return policy.default


def with_first(targets: list[Target], first: Target) -> list[Target]:
    """first, then the route's targets without it: the policy's pick, with the route behind it."""
    return [first, *(t for t in targets if t.ref != first.ref)]


def arm_draw(route: str, unit: str) -> float:
    """A number in [0, 1) that is the same for the same route and unit (a session or a request)."""
    digest = hashlib.sha256(f"{route}:{unit}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


@dataclass(slots=True)
class _Outcome:
    failed: bool
    latency: float
    cost: float


@dataclass
class _Arms:
    config: CanaryConfig
    static: deque[_Outcome]
    canary: deque[_Outcome]
    active: bool = True
    # Why it was switched off, and when (wall clock), with what the guard saw.
    reason: str = ""
    since: float = field(default_factory=time.time)
    seen: dict[str, Any] = field(default_factory=dict)


def _summary(window: deque[_Outcome]) -> dict[str, Any]:
    if not window:
        return {"requests": 0, "error_rate": None, "median_latency_s": None, "mean_cost_usd": None}
    answered = [o.latency for o in window if not o.failed]
    return {
        "requests": len(window),
        "error_rate": sum(o.failed for o in window) / len(window),
        "median_latency_s": statistics.median(answered) if answered else None,
        "mean_cost_usd": statistics.fmean(o.cost for o in window),
    }


class Canaries:
    """Each canary route's arms: which a request goes on, how each has done lately, and whether
    the canary still runs. Kept in memory per replica, as the rate limits are (ADR 0003): a
    replica judges the traffic it serves, and a restart starts the canary afresh."""

    def __init__(self, config: GatewayConfig):
        self._routes: dict[str, _Arms] = {}
        for name, route in config.routes.items():
            if route.canary is not None:
                size = route.canary.guard.window
                self._routes[name] = _Arms(route.canary, deque(maxlen=size), deque(maxlen=size))

    def routes(self) -> list[str]:
        return list(self._routes)

    def arm(self, route: str, unit: str) -> str:
        """canary, static, or "" for a route without a canary."""
        arms = self._routes.get(route)
        if arms is None:
            return ""
        if arms.active and arm_draw(route, unit) < arms.config.share:
            return CANARY
        return STATIC

    def policy(self, route: str) -> str:
        return self._routes[route].config.policy

    def observe(
        self, route: str, arm: str, *, failed: bool, latency: float, cost: float
    ) -> dict[str, Any] | None:
        """Count one finished request. Returns what the guard saw when this one switches the
        canary off, and None otherwise."""
        arms = self._routes.get(route)
        if arms is None or arm not in (STATIC, CANARY):
            return None
        window = arms.canary if arm == CANARY else arms.static
        window.append(_Outcome(failed, latency, cost))
        if not arms.active:
            return None
        reason = self._verdict(arms)
        if not reason:
            return None
        arms.active, arms.reason, arms.since = False, reason, time.time()
        arms.seen = {"canary": _summary(arms.canary), "static": _summary(arms.static)}
        log.warning("canary on route %s switched off: %s", route, reason)
        return {"reason": reason, **arms.seen}

    @staticmethod
    def _verdict(arms: _Arms) -> str:
        guard = arms.config.guard
        if len(arms.canary) < guard.min_requests or len(arms.static) < guard.min_requests:
            return ""
        canary, static = _summary(arms.canary), _summary(arms.static)
        rise = canary["error_rate"] - static["error_rate"]
        if rise > guard.max_error_rate_rise:
            return f"errors: {canary['error_rate']:.0%} against {static['error_rate']:.0%}"
        slow, fast = canary["median_latency_s"], static["median_latency_s"]
        if (
            slow is not None
            and fast
            and slow / fast > guard.max_latency_ratio
            and slow - fast >= guard.min_latency_rise_s
        ):
            return f"latency: median {slow:.1f} s against {fast:.1f} s"
        dear, cheap = canary["mean_cost_usd"], static["mean_cost_usd"]
        if cheap and dear / cheap > guard.max_cost_ratio:
            return f"cost: ${dear:.5f} a request against ${cheap:.5f}"
        return ""

    def pause(self, route: str, reason: str) -> None:
        arms = self._routes[route]
        arms.active, arms.reason, arms.since = False, reason, time.time()

    def resume(self, route: str) -> None:
        """Run the canary again, judged afresh: what it did before it was switched off no
        longer counts against it."""
        arms = self._routes[route]
        arms.canary.clear()
        arms.static.clear()
        arms.active, arms.reason, arms.since, arms.seen = True, "", time.time(), {}

    def is_active(self, route: str) -> bool:
        return self._routes[route].active

    def status(self) -> list[dict[str, Any]]:
        return [
            {
                "route": name,
                "policy": arms.config.policy,
                "share": arms.config.share,
                "active": arms.active,
                "reason": arms.reason,
                "since": arms.since,
                "canary": _summary(arms.canary),
                "static": _summary(arms.static),
                "when_switched_off": arms.seen,
            }
            for name, arms in self._routes.items()
        ]
