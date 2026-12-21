"""Unit tests for the parts that need no HTTP: keys, limits, breaker, cache, config."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError
from switchyard_gateway import keys as keylib
from switchyard_gateway.breaker import CircuitBreaker
from switchyard_gateway.cache import ResponseCache, is_cacheable, request_fingerprint
from switchyard_gateway.config import GatewayConfig, Price
from switchyard_gateway.keycache import KeyCache
from switchyard_gateway.limits import (
    BudgetTracker,
    RateLimiter,
    TokenBucket,
    seconds_until_utc_midnight,
)
from switchyard_gateway.pricing import PriceBook
from switchyard_gateway.records import Usage
from switchyard_gateway.redact import redact_messages, redact_text
from switchyard_gateway.routing import UnknownModel, is_allowed, resolve, visible_models
from switchyard_gateway.service import sli_result, task_tag
from switchyard_gateway.store import MemoryStore, StoreUnavailable
from switchyard_gateway.tokens import estimate_tokens

from .conftest import BASE_CONFIG


class Clock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


# ---- keys ------------------------------------------------------------------------------


def test_new_key_round_trip() -> None:
    record, plaintext = keylib.new_key(name="n", team="t")
    assert plaintext.startswith("sk-sy-")
    parsed = keylib.parse(plaintext)
    assert parsed is not None
    key_id, secret = parsed
    assert key_id == record.key_id
    assert keylib.verify(record, secret)
    assert not keylib.verify(record, secret + "x")
    assert secret not in record.secret_hash


@pytest.mark.parametrize(
    "value", ["", "sk-other-abc.def", "sk-sy-", "sk-sy-abc", "sk-sy-.secret", "sk-sy-abc."]
)
def test_parse_rejects_malformed_keys(value: str) -> None:
    assert keylib.parse(value) is None


def test_bearer_token() -> None:
    assert keylib.bearer_token("Bearer abc") == "abc"
    assert keylib.bearer_token("bearer abc") == "abc"
    assert keylib.bearer_token("Basic abc") is None
    assert keylib.bearer_token(None) is None
    assert keylib.bearer_token("Bearer ") is None


def test_public_view_hides_secrets() -> None:
    record, _ = keylib.new_key(name="n", team="t")
    view = record.public_view()
    assert "salt" not in view and "secret_hash" not in view


# ---- limits ----------------------------------------------------------------------------


def test_token_bucket_refills_over_time() -> None:
    clock = Clock()
    bucket = TokenBucket(rate_per_second=1.0, capacity=2.0, clock=clock)
    assert bucket.try_take() and bucket.try_take()
    assert not bucket.try_take()
    assert bucket.seconds_until() == pytest.approx(1.0)
    clock.now += 1.0
    assert bucket.try_take()


def test_rate_limiter_splits_limit_across_replicas() -> None:
    clock = Clock()
    limiter = RateLimiter(clock=clock)
    allowed = sum(limiter.check("k", 60)[0] for _ in range(100))
    assert allowed == 60
    limiter.set_replicas(3)
    allowed = sum(limiter.check("k2", 60)[0] for _ in range(100))
    assert allowed == 20
    ok, retry_after = limiter.check("k2", 60)
    assert not ok and retry_after >= 1


def test_budget_tracker_counts_pending_and_settled() -> None:
    tracker = BudgetTracker()
    today = tracker.day
    tracker.add_pending("k", 0.6, today)
    assert tracker.allows("k", 1.0, today)
    tracker.add_pending("k", 0.5, today)
    assert not tracker.allows("k", 1.0, today)
    tracker.mark_flushed({"k": 1.1}, today)
    assert tracker.spent("k", today) == pytest.approx(1.1)
    tracker.refresh({"k": 0.2}, today)
    assert tracker.spent("k", today) == pytest.approx(0.2)
    assert tracker.allows("k", None, today)


def test_budget_tracker_resets_at_a_new_day() -> None:
    tracker = BudgetTracker()
    tracker.add_pending("k", 5.0, tracker.day)
    tomorrow = date.fromordinal(tracker.day.toordinal() + 1)
    assert tracker.spent("k", tomorrow) == 0.0


def test_seconds_until_utc_midnight() -> None:
    noon = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    assert seconds_until_utc_midnight(noon) == 12 * 3600


# ---- circuit breaker -------------------------------------------------------------------


def test_breaker_opens_then_allows_one_trial() -> None:
    clock = Clock()
    breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=10, clock=clock)
    breaker.failure("p")
    assert breaker.allow("p")
    breaker.failure("p")
    assert breaker.is_open("p") and not breaker.allow("p")
    clock.now += 10
    assert breaker.allow("p")
    assert not breaker.allow("p"), "only one trial at a time"
    breaker.failure("p")
    assert not breaker.allow("p"), "a failed trial opens the circuit again"
    clock.now += 10
    assert breaker.allow("p")
    breaker.success("p")
    assert breaker.allow("p") and not breaker.is_open("p")


def test_breaker_ignores_results_of_calls_started_before_it_opened() -> None:
    clock = Clock()
    breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=10, clock=clock)
    slow_call = breaker.now()
    clock.now += 1
    breaker.failure("p", breaker.now())
    assert breaker.is_open("p")
    clock.now += 9.5
    breaker.failure("p", slow_call)  # a call that was hanging since before the circuit opened
    clock.now += 0.5
    assert breaker.allow("p"), "the stale failure did not restart the cooldown"
    breaker.success("p", slow_call)
    assert not breaker.allow("p"), "a stale success does not close the circuit either"
    breaker.success("p", breaker.now())
    assert breaker.allow("p") and not breaker.is_open("p")


def test_breaker_release_ends_an_inconclusive_trial() -> None:
    clock = Clock()
    breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=5, clock=clock)
    breaker.failure("p")
    clock.now += 5
    assert breaker.allow("p")
    breaker.release("p")
    assert breaker.allow("p")


# ---- cache -----------------------------------------------------------------------------


def test_cacheable_requests() -> None:
    assert is_cacheable({"temperature": 0})
    assert not is_cacheable({"temperature": 0.7})
    assert not is_cacheable({})
    assert not is_cacheable({"temperature": 0, "stream": True})


def test_fingerprint_ignores_stream_and_user() -> None:
    a = {"model": "m", "messages": [{"role": "user", "content": "x"}], "user": "u1"}
    b = {**a, "user": "u2", "stream": False}
    assert request_fingerprint(a) == request_fingerprint(b)
    assert request_fingerprint(a) != request_fingerprint({**a, "model": "other"})


def test_cache_expires_and_evicts() -> None:
    clock = Clock()
    cache = ResponseCache(max_entries=2, ttl_seconds=10, clock=clock)
    cache.put("k", "f1", {"a": 1}, "p", "m", Usage(1, 1))
    cache.put("k", "f2", {"a": 2}, "p", "m", Usage(1, 1))
    assert cache.get("k", "f1") is not None
    cache.put("k", "f3", {"a": 3}, "p", "m", Usage(1, 1))
    assert cache.get("k", "f2") is None, "least recently used entry is evicted"
    assert cache.get("other-key", "f1") is None, "entries are scoped to a key"
    clock.now += 11
    assert cache.get("k", "f1") is None


# ---- redaction, pricing, small helpers -------------------------------------------------


def test_redact_text() -> None:
    text, count = redact_text(
        "Mail jane.doe@example.com, call (505) 555-0199, SSN 123-45-6789, card 4111 1111 1111 1111."
    )
    assert "jane.doe" not in text and "555-0199" not in text and "123-45-6789" not in text
    assert "4111" not in text
    assert all(label in text for label in ("[EMAIL]", "[PHONE]", "[SSN]", "[CARD]"))
    assert count == 4


def test_redact_messages_handles_text_parts() -> None:
    messages = [{"role": "user", "content": [{"type": "text", "text": "me@x.io"}]}]
    cleaned, count = redact_messages(messages)
    assert cleaned[0]["content"][0]["text"] == "[EMAIL]"
    assert messages[0]["content"][0]["text"] == "me@x.io", "the input is not modified"
    assert count == 1


def test_price_book() -> None:
    prices = PriceBook({"p/m": Price(input_per_mtok=3.0, output_per_mtok=15.0)})
    assert prices.cost("p", "m", Usage(1_000_000, 100_000)) == pytest.approx(4.5)
    assert prices.cost("p", "unknown", Usage(10, 10)) == 0.0


def test_task_tag_and_estimate() -> None:
    assert task_tag(None) == "untagged"
    assert task_tag("  Summarize Ticket! ") == "summarize-ticket-"
    assert len(task_tag("x" * 500)) == 64
    assert estimate_tokens(0) == 0
    assert estimate_tokens(400) == 100


# ---- config and routing ----------------------------------------------------------------


def test_config_rejects_unknown_provider() -> None:
    bad = {**BASE_CONFIG, "routes": {"r": {"targets": [{"provider": "nope", "model": "m"}]}}}
    with pytest.raises(ValidationError):
        GatewayConfig.model_validate(bad)


def test_config_rejects_slash_in_route_name() -> None:
    bad = {**BASE_CONFIG, "routes": {"a/b": BASE_CONFIG["routes"]["default"]}}
    with pytest.raises(ValidationError):
        GatewayConfig.model_validate(bad)


def test_config_requires_a_price_for_every_route_target() -> None:
    with pytest.raises(ValidationError, match="has no price"):
        GatewayConfig.model_validate({**BASE_CONFIG, "pricing": {}})


def test_config_version_ignores_prices() -> None:
    a = GatewayConfig.model_validate(BASE_CONFIG)
    cheaper = {k: {"input_per_mtok": 0, "output_per_mtok": 0} for k in BASE_CONFIG["pricing"]}
    b = GatewayConfig.model_validate({**BASE_CONFIG, "pricing": cheaper})
    assert a.version == b.version and a.version.startswith("static-")


def test_resolve_routes_and_direct_targets() -> None:
    config = GatewayConfig.model_validate(BASE_CONFIG)
    route = resolve(config, "default")
    assert route.route == "default" and [t.provider for t in route.targets] == ["fake-a", "fake-b"]
    direct = resolve(config, "fake-b/some-model")
    assert direct.route == "direct" and direct.targets[0].ref == "fake-b/some-model"
    with pytest.raises(UnknownModel):
        resolve(config, "nope")
    with pytest.raises(UnknownModel):
        resolve(config, "unknown-provider/model")


def test_allowlist_patterns() -> None:
    assert is_allowed(["*"], "anything")
    assert is_allowed(["fake-b/*"], "fake-b/x")
    assert not is_allowed(["fake-b/*"], "default")
    config = GatewayConfig.model_validate(BASE_CONFIG)
    assert visible_models(config, ["default"]) == ["default"]
    assert set(visible_models(config, ["*"])) == {
        "default",
        "only-a",
        "fake-a/fake-small",
        "fake-b/fake-small",
    }


# ---- key cache -------------------------------------------------------------------------


async def test_key_cache_serves_cached_keys_while_degraded() -> None:
    clock = Clock()
    store = MemoryStore()
    record, _ = keylib.new_key(name="n", team="t")
    await store.create_key(record, "test")
    cache = KeyCache(store, grace_seconds=60, clock=clock)
    await cache.refresh()
    store.failing = True
    with pytest.raises(StoreUnavailable):
        await cache.refresh()
    assert (await cache.get(record.key_id)) is not None
    with pytest.raises(StoreUnavailable):
        await cache.get("000000000000")
    clock.now += 61
    with pytest.raises(StoreUnavailable):
        await cache.get(record.key_id)


async def test_key_cache_finds_new_keys_and_remembers_misses() -> None:
    clock = Clock()
    store = MemoryStore()
    cache = KeyCache(store, grace_seconds=60, clock=clock)
    await cache.refresh()
    record, _ = keylib.new_key(name="n", team="t")
    await store.create_key(record, "test")
    assert (await cache.get(record.key_id)) is not None, "a key made on another replica"
    assert (await cache.get("aaaaaaaaaaaa")) is None
    missing, _ = keylib.new_key(name="m", team="t")
    assert (await cache.get(missing.key_id)) is None
    await store.create_key(missing, "test")
    assert (await cache.get(missing.key_id)) is None, "a miss is remembered briefly"
    clock.now += 6
    assert (await cache.get(missing.key_id)) is not None


async def test_key_cache_limits_database_lookups_for_unknown_keys() -> None:
    clock = Clock()
    store = MemoryStore()
    cache = KeyCache(store, grace_seconds=60, miss_lookups_per_second=1, clock=clock)
    await cache.refresh()
    lookups = 0
    original = store.get_key

    async def counting_get(key_id: str):  # type: ignore[no-untyped-def]
        nonlocal lookups
        lookups += 1
        return await original(key_id)

    store.get_key = counting_get  # type: ignore[method-assign]
    for i in range(20):
        await cache.get(f"{i:012x}")
    assert lookups == 2, "the bucket holds two lookups, then refuses without asking the store"


def test_a_provider_address_can_come_from_the_environment(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from switchyard_gateway.config import UNSET_URL, ProviderConfig
    from switchyard_gateway.providers import build_provider

    home = ProviderConfig.model_validate({"kind": "openai", "base_url_env": "HOME_GPU_URL"})
    monkeypatch.delenv("HOME_GPU_URL", raising=False)
    assert home.url() == UNSET_URL, "unset: an address that cannot resolve, not a crash"
    monkeypatch.setenv("HOME_GPU_URL", "http://100.64.0.9:8090/v1/")
    assert home.url() == "http://100.64.0.9:8090/v1/"
    assert str(build_provider("home", home)._client.base_url) == "http://100.64.0.9:8090/v1/"  # type: ignore[attr-defined]
    for both_or_neither in ({"base_url": "http://a/v1", "base_url_env": "X"}, {}):
        with pytest.raises(ValidationError, match="one of base_url and base_url_env"):
            ProviderConfig.model_validate({"kind": "openai", **both_or_neither})


def test_an_openai_style_provider_caps_answers_that_name_no_limit() -> None:
    from switchyard_gateway.config import ProviderConfig
    from switchyard_gateway.providers import build_provider

    capped = ProviderConfig.model_validate(
        {"kind": "openai", "base_url": "http://a/v1", "max_output_tokens": 32000}
    )
    provider = build_provider("a", capped)
    messages = [{"role": "user", "content": "hi"}]
    body = provider._request_body({"messages": messages}, "m", stream=False)  # type: ignore[attr-defined]
    assert body["max_tokens"] == 32000
    asked = provider._request_body({"messages": messages, "max_tokens": 50}, "m", stream=False)  # type: ignore[attr-defined]
    assert asked["max_tokens"] == 50, "a request's own limit is kept"
    newer = provider._request_body(  # type: ignore[attr-defined]
        {"messages": messages, "max_completion_tokens": 70}, "m", stream=False
    )
    assert "max_tokens" not in newer and newer["max_completion_tokens"] == 70
    plain = ProviderConfig.model_validate({"kind": "openai", "base_url": "http://a/v1"})
    body = build_provider("a", plain)._request_body({"messages": messages}, "m", stream=False)  # type: ignore[attr-defined]
    assert "max_tokens" not in body, "no cap unless one is set"


def test_the_availability_objective_counts_only_the_gateways_own_failures() -> None:
    assert sli_result("ok", 200) == "good"
    assert sli_result("error", 502) == "bad" and sli_result("error", 504) == "bad"
    assert sli_result("stream_error", 200) == "bad", "a stream cut short failed the caller"
    assert sli_result("error", 400) == "", "the client's own bad request"
    assert sli_result("client_cancelled", 499) == "", "the client went away"


def test_the_stack_lets_the_gateway_write_its_logs_before_killing_it() -> None:
    """Uvicorn waits up to its graceful timeout for requests in flight, and only then does the
    gateway write its last ledger records and request logs. Docker and Kubernetes must wait
    longer than that, or a request answered just before a restart is lost from the logs."""
    import re
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[2]
    main = (root / "gateway/src/switchyard_gateway/__main__.py").read_text()
    graceful = int(re.search(r"timeout_graceful_shutdown=(\d+)", main).group(1))  # type: ignore[union-attr]
    compose = yaml.safe_load((root / "compose.yaml").read_text())
    stop = compose["services"]["gateway"]["stop_grace_period"]
    assert int(stop.rstrip("s")) >= graceful + 10, "Docker's stop must outlast the graceful wait"
    manifests = yaml.safe_load_all((root / "deploy/gke/k8s/gateway.yaml").read_text())
    deployment = next(m for m in manifests if m and m.get("kind") == "Deployment")
    pod = deployment["spec"]["template"]["spec"]
    assert pod["terminationGracePeriodSeconds"] >= graceful + 10
    (container,) = [c for c in pod["containers"] if c["name"] == "gateway"]
    probe = container["livenessProbe"]
    assert probe["timeoutSeconds"] * probe["failureThreshold"] >= 30, "busy is not dead"
