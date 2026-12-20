"""Records the gateway passes between its parts."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(slots=True)
class KeyRecord:
    """A caller's API key. Only a salted hash of the secret is ever stored."""

    key_id: str
    name: str
    team: str
    salt: str
    secret_hash: str
    allowed_models: list[str] = field(default_factory=lambda: ["*"])
    rpm: int = 600
    daily_budget_usd: float | None = None
    sensitive: bool = False
    redact: bool = False
    # Share of requests whose content is kept, redacted, for evaluation. 0 keeps none. Ignored for
    # sensitive keys, whose content is never kept.
    sample_rate: float = 0.0
    created_at: datetime = field(default_factory=utcnow)
    revoked_at: datetime | None = None

    @property
    def active(self) -> bool:
        return self.revoked_at is None

    def public_view(self) -> dict[str, object]:
        """Everything about the key except its salt and hash."""
        return {
            "key_id": self.key_id,
            "name": self.name,
            "team": self.team,
            "allowed_models": list(self.allowed_models),
            "rpm": self.rpm,
            "daily_budget_usd": self.daily_budget_usd,
            "sensitive": self.sensitive,
            "redact": self.redact,
            "sample_rate": self.sample_rate,
            "created_at": self.created_at.isoformat(),
            "revoked_at": self.revoked_at.isoformat() if self.revoked_at else None,
        }


@dataclass(slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    estimated: bool = False


@dataclass(slots=True)
class RequestRecord:
    """One request's facts. Holds no prompt or response text, only a hash of the prompt."""

    request_id: str
    ts: datetime
    key_id: str
    team: str
    task: str
    route: str
    provider: str
    model: str
    status: int
    outcome: str
    stream: bool
    session: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    usage_estimated: bool = False
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    ttft_ms: float | None = None
    upstream_ms: float | None = None
    overhead_ms: float | None = None
    cache_hit: bool = False
    fallbacks: int = 0
    policy_version: str = ""
    prompt_hash: str = ""
    error_type: str | None = None
    replica_id: str = ""
    # The gateway batch this request was sent in, or "" for a request answered on its own.
    batch_id: str = ""
    # Phase 5. arm: "canary" or "static" on a route with a canary, else "". policy: the policy
    # that routed a canary request. planned: the target tried first, before any fallback.
    arm: str = ""
    policy: str = ""
    planned: str = ""
    # The route's shadow policy, its pick, and what the pick would have cost for the same tokens.
    shadow_policy: str = ""
    shadow_target: str = ""
    shadow_cost_usd: float | None = None

    @property
    def day(self) -> date:
        return self.ts.date()


@dataclass(slots=True)
class Sample:
    """A request's content, kept for evaluation because its key opted in. Redacted before it
    is stored, and deleted after the retention period."""

    request_id: str
    ts: datetime
    key_id: str
    team: str
    task: str
    session: str
    route: str
    provider: str
    model: str
    outcome: str
    messages: str  # the request's messages as JSON, possibly cut short
    response: str
    redactions: int = 0
    truncated: bool = False


@dataclass(slots=True)
class BatchRecord:
    """A batch of requests sent to a provider's batch API, kept until its results are counted.

    Holds no prompt or response text: only who sent it, where it went, the ids that tie each
    result back to the caller's request, and each request's prompt hash for the ledger.
    """

    batch_id: str
    ts: datetime
    key_id: str
    team: str
    task: str
    session: str
    route: str
    provider: str
    model: str
    provider_batch_id: str
    # One entry per request, in the order sent: {"custom_id": the caller's id,
    # "prompt_hash": ...}. The provider is sent each entry's position, never the caller's id.
    items: list[dict[str, Any]]
    # The most the batch can cost: estimated input and the full max_tokens of output, at
    # batch prices. Counted against the key's budget until the real cost replaces it.
    estimate_usd: float
    # The caller's own name for the batch, so a retried submission returns the batch already
    # sent instead of paying for it twice. Unique per key; "" for none.
    idempotency_key: str = ""
    status: str = "open"  # "open" until its results are counted, then "accounted"
    cost_usd: float = 0.0
    accounted_at: datetime | None = None
    deleted: bool = False
