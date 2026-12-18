"""Turns the model a caller asked for into the ordered list of targets to try.

A caller can name a route (``default``), which the routing config expands into targets
with fallbacks, or one provider's model directly (``fake-a/fake-small``), which has no
fallback. Phase 1 routes are static. The Phase 5 router replaces ``resolve`` with a
learned policy, and the request record already carries the policy version.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase

from .config import GatewayConfig, Target


@dataclass(frozen=True, slots=True)
class Resolution:
    route: str
    targets: list[Target]


class UnknownModel(LookupError):
    pass


def resolve(config: GatewayConfig, requested: str) -> Resolution:
    route = config.routes.get(requested)
    if route is not None:
        return Resolution(route=requested, targets=list(route.targets))
    provider, sep, model = requested.partition("/")
    if sep and model and provider in config.providers:
        return Resolution(route="direct", targets=[Target(provider=provider, model=model)])
    raise UnknownModel(requested)


def is_allowed(allowed_patterns: list[str], requested: str) -> bool:
    return any(fnmatchcase(requested, pattern) for pattern in allowed_patterns)


def visible_models(config: GatewayConfig, allowed_patterns: list[str]) -> list[str]:
    """Routes and direct targets this key may call, for GET /v1/models."""
    names = list(config.routes)
    for route in config.routes.values():
        names.extend(target.ref for target in route.targets)
    # Any priced model of a configured provider can be called directly, so it is listed too.
    names.extend(ref for ref in sorted(config.pricing) if ref.partition("/")[0] in config.providers)
    seen: dict[str, None] = {}
    for name in names:
        if is_allowed(allowed_patterns, name):
            seen.setdefault(name, None)
    return list(seen)
