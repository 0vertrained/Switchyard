"""The request path: admission, routing, retries, fallback and accounting.

Order of checks for POST /v1/chat/completions, cheapest first:

1. concurrency cap (503)      5. route lookup (404) and key's model allowlist (403)
2. API key (401, or 503)      6. rate limit (429) and daily budget (429)
3. body size (413)            7. redaction, cache lookup
4. body shape (400)           8. targets in order: retries, then fallback

Only requests that get past step 6 are written to the ledger. Refusals are counted in
metrics instead, so a flood of bad requests cannot turn into a flood of database writes.

Batches (POST /v1/batches) pass the same checks in the same order; see batches.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import random
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, TypeVar

import anyio
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from opentelemetry import trace
from pydantic import ValidationError
from starlette.types import Receive, Scope, Send

from . import keys as keylib
from .breaker import CircuitBreaker
from .cache import CachedResponse, ResponseCache, is_cacheable, request_fingerprint
from .config import GatewayConfig, Settings, Target
from .keycache import KeyCache
from .ledger import Ledger
from .limits import BudgetTracker, RateLimiter, seconds_until_utc_midnight
from .models import ChatRequest, error_body, stream_wants_usage
from .policy import CANARY, Canaries, Features, choose, with_first
from .pricing import PriceBook
from .providers import Provider, ProviderError, UpstreamStream
from .records import KeyRecord, RequestRecord, Sample, Usage, utcnow
from .redact import redact_messages, redact_text
from .requestlog import RequestLog
from .routing import Resolution, UnknownModel, is_allowed, resolve
from .store import Store, StoreUnavailable
from .telemetry import Metrics, TaskLabels

log = logging.getLogger(__name__)
tracer = trace.get_tracer("switchyard.gateway")

T = TypeVar("T")

_TASK_CHARS = re.compile(r"[^a-z0-9_.:-]")
_SESSION_CHARS = re.compile(r"[^A-Za-z0-9_.:-]")
_MAX_HONORED_RETRY_AFTER = 2.0


class GatewayError(Exception):
    def __init__(
        self,
        status: int,
        message: str,
        type_: str,
        code: str | None = None,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.message = message
        self.type = type_
        self.code = code
        self.headers = headers or {}

    def response(self, request_id: str) -> JSONResponse:
        headers = {"X-Switchyard-Request-Id": request_id, **self.headers}
        return JSONResponse(
            error_body(self.message, self.type, self.code), status_code=self.status, headers=headers
        )


@dataclass
class Call:
    """One request's state as it moves through the gateway."""

    request_id: str
    started: float
    ts: Any
    key: KeyRecord
    task: str
    route: str
    body: dict[str, Any]
    stream: bool
    prompt_hash: str
    session: str = ""
    sampled: bool = False
    upstream_seconds: float = 0.0
    sleep_seconds: float = 0.0
    fallbacks: int = 0
    last_target: Target | None = None
    attempt_started: float | None = None
    # Phase 5: the route's canary arm and the policy that routed it, the target planned first,
    # and the shadow policy's pick.
    arm: str = ""
    policy: str = ""
    planned: str = ""
    shadow_policy: str = ""
    shadow_target: Target | None = None


@dataclass
class _StreamState:
    first_sent: float | None = None
    completed: bool = False
    error: ProviderError | None = None
    closed: bool = False


class _ClosingStreamResponse(StreamingResponse):
    """A streaming response that always runs its cleanup, even if the client leaves
    before the first byte and the body is never iterated."""

    def __init__(
        self,
        content: AsyncIterator[bytes],
        on_close: Callable[[], Awaitable[None]],
        **kwargs: Any,
    ):
        super().__init__(content, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._on_close()


def task_tag(value: str | None) -> str:
    if not value:
        return "untagged"
    cleaned = _TASK_CHARS.sub("-", value.strip().lower())[:64]
    return cleaned or "untagged"


def session_tag(value: str | None) -> str:
    """The session a request belongs to, such as an agent's run, as the caller named it.
    Case is kept; anything outside letters, digits and ``_.:-`` becomes ``-``."""
    if not value:
        return ""
    return _SESSION_CHARS.sub("-", value.strip())[:64]


def sample_draw(request_id: str) -> float:
    """A number in [0, 1) that is the same for the same request, from its random id."""
    return int(request_id[4:12], 16) / 0x1_0000_0000


def estimate_tokens(chars: int) -> int:
    """About four characters per token for English text. Used only when a provider
    does not report usage, and every such record is marked as estimated."""
    return max(1, round(chars / 4)) if chars else 0


def _content_chars(messages: list[dict[str, Any]]) -> int:
    total = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    total += len(part["text"])
    return total


async def read_body(request: Request, limit: int) -> bytes:
    too_large = GatewayError(
        413,
        f"request body is larger than {limit} bytes",
        "invalid_request_error",
        "request_too_large",
    )
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise too_large
        except ValueError:
            raise GatewayError(
                400, "invalid Content-Length", "invalid_request_error", "invalid_request"
            ) from None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise too_large
        chunks.append(chunk)
    return b"".join(chunks)


def _validation_message(exc: ValidationError) -> str:
    first = exc.errors()[0]
    where = ".".join(str(p) for p in first.get("loc", ()))
    return f"invalid request: {where}: {first.get('msg', 'invalid value')}"


class Gateway:
    def __init__(
        self,
        settings: Settings,
        config: GatewayConfig,
        store: Store,
        providers: dict[str, Provider],
        metrics: Metrics,
    ):
        self.settings = settings
        self.config = config
        self.policy_version = config.version
        self.store = store
        self.providers = providers
        self.metrics = metrics
        self.prices = PriceBook(config.pricing)
        self.breaker = CircuitBreaker(
            config.breaker.failure_threshold, config.breaker.cooldown_seconds
        )
        self.limiter = RateLimiter()
        self.budgets = BudgetTracker()
        self.keys = KeyCache(store, settings.degraded_grace_seconds)
        self.ledger = Ledger(store, self.budgets, on_drop=metrics.ledger_dropped.inc)
        self.request_log = RequestLog(settings.request_log_dir, settings.replica_id)
        self.cache = ResponseCache(
            settings.response_cache_entries, settings.response_cache_ttl_seconds
        )
        self.task_labels = TaskLabels(settings.task_label_limit)
        self.canaries = Canaries(config)
        for route in self.canaries.routes():
            metrics.canary_active.labels(route).set(1)
        self._background: set[asyncio.Task[Any]] = set()
        from .batches import Batches  # here, not at the top: batches imports this module

        self.batches = Batches(self)
        self.inflight = 0
        self.started = False
        self._hash_key = settings.prompt_hash_key.encode() if settings.prompt_hash_key else None
        self._tasks: list[asyncio.Task[None]] = []

    # ---- lifecycle -------------------------------------------------------------------

    async def start(self) -> None:
        deadline = time.monotonic() + self.settings.startup_timeout_seconds
        while True:
            try:
                await self.store.start()
                break
            except Exception as exc:
                if time.monotonic() > deadline:
                    raise
                log.warning("store not ready yet (%s); retrying", exc)
                await asyncio.sleep(1)
        try:
            await self.keys.refresh()
            await self.ledger.refresh_budgets()
            self.budgets.set_reserved(await self.store.open_batch_estimates())
            await self._heartbeat_once()
        except StoreUnavailable as exc:
            log.warning("could not load keys at startup: %s", exc)
        self._tasks = [
            asyncio.create_task(self._refresh_loop(), name="refresh"),
            asyncio.create_task(self._ledger_loop(), name="ledger"),
            asyncio.create_task(
                self.request_log.run(self.settings.request_log_flush_seconds), name="requestlog"
            ),
            asyncio.create_task(self._heartbeat_loop(), name="heartbeat"),
            asyncio.create_task(self._purge_loop(), name="purge"),
            asyncio.create_task(self.batches.run(self.settings.batch_poll_seconds), name="batches"),
        ]
        self.started = True

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        try:
            await self.ledger.flush()
        except Exception:
            log.exception("final ledger flush failed; %d records lost", len(self.ledger))
        try:
            await self.request_log.flush()
        except Exception:
            log.exception("final request log flush failed")
        for provider in self.providers.values():
            await provider.aclose()
        await self.store.close()

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.cache_refresh_seconds)
            try:
                await self.keys.refresh()
                await self.ledger.refresh_budgets()
                self.budgets.set_reserved(await self.store.open_batch_estimates())
            except StoreUnavailable as exc:
                log.warning("refresh failed, serving cached keys: %s", exc)
            except Exception:
                log.exception("refresh failed")
            self.metrics.degraded.set(1 if self.keys.degraded else 0)

    async def _ledger_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.ledger_flush_seconds)
            try:
                await self.ledger.flush()
            except StoreUnavailable as exc:
                log.warning("ledger flush failed, will retry: %s", exc)
            except Exception:
                log.exception("ledger flush failed")
            self.metrics.ledger_queue.set(len(self.ledger))

    async def purge_samples(self) -> int:
        cutoff = utcnow() - timedelta(days=self.settings.sample_retention_days)
        return await self.store.purge_samples(cutoff)

    async def _purge_loop(self) -> None:
        while True:
            try:
                purged = await self.purge_samples()
                if purged:
                    log.info("deleted %d content samples past their retention", purged)
            except StoreUnavailable:
                pass
            except Exception:
                log.exception("sample purge failed")
            await asyncio.sleep(3600)

    async def _heartbeat_once(self) -> None:
        await self.store.heartbeat(self.settings.replica_id)
        window = self.settings.heartbeat_seconds * 3
        live = await self.store.live_replicas(window)
        self.limiter.set_replicas(live)
        self.metrics.replicas.set(self.limiter.replicas)

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.heartbeat_seconds)
            try:
                await self._heartbeat_once()
            except StoreUnavailable:
                pass
            except Exception:
                log.exception("heartbeat failed")

    def ready(self) -> tuple[bool, dict[str, Any]]:
        detail = {
            "started": self.started,
            "keys_loaded": self.keys.loaded,
            "degraded": self.keys.degraded,
            "replicas": self.limiter.replicas,
            "policy_version": self.policy_version,
        }
        ok = (
            self.started
            and self.keys.loaded
            and (not self.keys.degraded or self.keys.within_grace())
        )
        return ok, detail

    # ---- admission -------------------------------------------------------------------

    def _acquire_slot(self) -> None:
        if self.inflight >= self.settings.max_concurrency:
            self.metrics.rejected.labels("overloaded").inc()
            raise GatewayError(
                503,
                "the gateway is at capacity; try again shortly",
                "service_unavailable",
                "overloaded",
                {"Retry-After": "1"},
            )
        self.inflight += 1
        self.metrics.inflight.set(self.inflight)

    def _release_slot(self) -> None:
        self.inflight -= 1
        self.metrics.inflight.set(self.inflight)

    async def authenticate(self, authorization: str | None) -> KeyRecord:
        token = keylib.bearer_token(authorization)
        parsed = keylib.parse(token) if token else None
        if parsed is None:
            self.metrics.rejected.labels("auth").inc()
            raise GatewayError(
                401, "missing or malformed API key", "authentication_error", "invalid_api_key"
            )
        key_id, secret = parsed
        try:
            record = await self.keys.get(key_id)
        except StoreUnavailable:
            self.metrics.rejected.labels("key_store_unavailable").inc()
            raise GatewayError(
                503,
                "the key store is unavailable; try again shortly",
                "service_unavailable",
                "key_store_unavailable",
                {"Retry-After": "5"},
            ) from None
        if record is None or not keylib.verify(record, secret):
            self.metrics.rejected.labels("auth").inc()
            raise GatewayError(401, "invalid API key", "authentication_error", "invalid_api_key")
        return record

    def _prompt_hash(self, messages: list[dict[str, Any]]) -> str:
        canonical = json.dumps(
            messages, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
        if self._hash_key is not None:
            return hmac.new(self._hash_key, canonical, hashlib.sha256).hexdigest()[:32]
        return hashlib.sha256(canonical).hexdigest()[:32]

    # ---- the request path ------------------------------------------------------------

    async def handle_chat(self, request: Request) -> Response:
        request_id = "req_" + uuid.uuid4().hex
        started = time.perf_counter()
        try:
            self._acquire_slot()
        except GatewayError as err:
            return err.response(request_id)
        release = True
        try:
            response = await self._chat(request, request_id, started)
            if isinstance(response, _ClosingStreamResponse):
                release = False  # the stream gives its slot back when it closes
            return response
        except GatewayError as err:
            return err.response(request_id)
        finally:
            if release:
                self._release_slot()

    async def _chat(self, request: Request, request_id: str, started: float) -> Response:
        ts = utcnow()
        key = await self.authenticate(request.headers.get("authorization"))
        raw = await read_body(request, self.settings.max_request_bytes)
        try:
            body = json.loads(raw)
        except ValueError:
            raise GatewayError(
                400, "request body is not valid JSON", "invalid_request_error", "invalid_json"
            ) from None
        if not isinstance(body, dict):
            raise GatewayError(
                400,
                "request body must be a JSON object",
                "invalid_request_error",
                "invalid_request",
            )
        try:
            parsed = ChatRequest.model_validate(body)
        except ValidationError as exc:
            raise GatewayError(
                400, _validation_message(exc), "invalid_request_error", "invalid_request"
            ) from None

        requested = parsed.model
        try:
            resolution = resolve(self.config, requested)
        except UnknownModel:
            self.metrics.rejected.labels("unknown_model").inc()
            raise GatewayError(
                404,
                f"model {requested!r} is not a route or provider/model on this gateway",
                "not_found_error",
                "model_not_found",
            ) from None
        unpriced = [t.ref for t in resolution.targets if not self.prices.known(t.provider, t.model)]
        if unpriced:
            self.metrics.rejected.labels("model_not_priced").inc()
            raise GatewayError(
                403,
                f"{unpriced[0]!r} has no price on this gateway, so it cannot be called",
                "permission_error",
                "model_not_priced",
            )
        if not is_allowed(key.allowed_models, requested):
            self.metrics.rejected.labels("model_not_allowed").inc()
            raise GatewayError(
                403,
                f"this key may not use {requested!r}",
                "permission_error",
                "model_not_allowed",
            )
        allowed, retry_after = self.limiter.check(key.key_id, key.rpm)
        if not allowed:
            self.metrics.rejected.labels("rate_limit").inc()
            raise GatewayError(
                429,
                f"rate limit of {key.rpm} requests per minute reached",
                "rate_limit_error",
                "rate_limit_exceeded",
                {"Retry-After": str(int(retry_after))},
            )
        if not self.budgets.allows(key.key_id, key.daily_budget_usd):
            self.metrics.rejected.labels("budget").inc()
            raise GatewayError(
                429,
                "this key has spent its daily budget",
                "rate_limit_error",
                "budget_exceeded",
                {"Retry-After": str(seconds_until_utc_midnight())},
            )

        if key.redact:
            body["messages"], hits = redact_messages(body["messages"])
            if hits:
                self.metrics.redactions.inc(hits)
        call = Call(
            request_id=request_id,
            started=started,
            ts=ts,
            key=key,
            task=task_tag(request.headers.get("x-switchyard-task")),
            route=resolution.route,
            body=body,
            stream=parsed.stream,
            prompt_hash="" if key.sensitive else self._prompt_hash(body["messages"]),
            session=session_tag(request.headers.get("x-switchyard-session")),
            sampled=(
                not key.sensitive
                and key.sample_rate > 0
                and sample_draw(request_id) < key.sample_rate
            ),
        )

        resolution = self._route_by_policy(call, resolution, body)

        fingerprint = None
        if not call.stream and not key.sensitive and is_cacheable(body):
            fingerprint = request_fingerprint(body)
            hit = self.cache.get(key.key_id, fingerprint)
            if hit is not None:
                return self._from_cache(call, hit)

        if call.stream:
            return await self._stream(call, resolution)
        return await self._complete(call, resolution, fingerprint)

    def _route_by_policy(
        self, call: Call, resolution: Resolution, body: dict[str, Any]
    ) -> Resolution:
        """Ask the route's shadow policy what it would pick, and put the request on the
        canary's arm or the rest; on the canary's, its policy's pick goes first."""
        route = self.config.routes.get(resolution.route)
        if route is None or not (route.shadow or route.canary):
            call.planned = resolution.targets[0].ref
            return resolution
        features = Features(
            task=call.task,
            input_tokens=estimate_tokens(_content_chars(body["messages"])),
            stream=call.stream,
            tools=bool(body.get("tools")),
        )
        if route.shadow:
            call.shadow_policy = route.shadow
            pick = choose(self.config.policies[route.shadow], features)
            call.shadow_target = pick or resolution.targets[0]
        call.arm = self.canaries.arm(resolution.route, call.session or call.request_id)
        if call.arm == CANARY:
            call.policy = self.canaries.policy(resolution.route)
            pick = choose(self.config.policies[call.policy], features)
            if pick is not None:
                resolution = Resolution(resolution.route, with_first(resolution.targets, pick))
        call.planned = resolution.targets[0].ref
        return resolution

    def _in_background(self, work: Coroutine[Any, Any, Any], what: str) -> None:
        task = asyncio.get_running_loop().create_task(work)
        self._background.add(task)

        def done(finished: asyncio.Task[Any]) -> None:
            self._background.discard(finished)
            if not finished.cancelled() and finished.exception() is not None:
                log.warning("%s failed: %s", what, finished.exception())

        task.add_done_callback(done)

    async def _try_targets(
        self,
        call: Call,
        resolution: Resolution,
        attempt: Callable[[Provider, Target], Awaitable[T]],
    ) -> tuple[Target, T]:
        """Try each target in order, retrying each per its provider's settings."""
        failures: list[tuple[str, ProviderError]] = []
        for index, target in enumerate(resolution.targets):
            if index > 0:
                call.fallbacks += 1
                self.metrics.fallbacks.labels(call.route).inc()
            provider = self.providers[target.provider]
            tries = provider.config.max_retries + 1
            for attempt_no in range(tries):
                if not self.breaker.allow(target.provider):
                    failures.append(
                        (
                            target.provider,
                            ProviderError("circuit open", kind="circuit_open"),
                        )
                    )
                    break
                call.last_target = target
                call.attempt_started = self.breaker.now()
                settled = False
                delay: float | None = None
                began = time.perf_counter()
                try:
                    with tracer.start_as_current_span(
                        "switchyard.attempt",
                        attributes={
                            "switchyard.route": call.route,
                            "switchyard.provider": target.provider,
                            "switchyard.model": target.model,
                            "switchyard.attempt": attempt_no,
                        },
                    ):
                        result = await attempt(provider, target)
                    self.breaker.success(target.provider, call.attempt_started)
                    settled = True
                    return target, result
                except ProviderError as err:
                    failures.append((target.provider, err))
                    self.metrics.upstream_errors.labels(target.provider, err.kind).inc()
                    if err.counts_against_provider:
                        self.breaker.failure(target.provider, call.attempt_started)
                        settled = True
                    if not err.fallback:
                        raise GatewayError(
                            err.status or 400, err.message, "invalid_request_error", err.kind
                        ) from None
                    if err.retryable and attempt_no + 1 < tries:
                        delay = self._backoff(attempt_no, err.retry_after)
                finally:
                    call.upstream_seconds += time.perf_counter() - began
                    if not settled:
                        self.breaker.release(target.provider, call.attempt_started)
                    self.metrics.circuit_open.labels(target.provider).set(
                        1 if self.breaker.is_open(target.provider) else 0
                    )
                if delay is None:
                    break
                call.sleep_seconds += delay
                await asyncio.sleep(delay)
        raise self._all_failed(failures)

    @staticmethod
    def _backoff(attempt_no: int, retry_after: float | None) -> float | None:
        """Seconds to wait before retrying the same target, or None to move on."""
        if retry_after is not None:
            return retry_after if retry_after <= _MAX_HONORED_RETRY_AFTER else None
        return random.uniform(0, min(2.0, 0.2 * 2**attempt_no))  # noqa: S311 - jitter, not crypto

    def _all_failed(self, failures: list[tuple[str, ProviderError]]) -> GatewayError:
        kinds = {err.kind for _, err in failures}
        summary = "; ".join(f"{name}: {err.kind}" for name, err in failures[-6:])
        if kinds == {"unsupported_request"}:
            return GatewayError(
                400, failures[-1][1].message, "invalid_request_error", "unsupported_request"
            )
        if kinds == {"circuit_open"}:
            cooldown = str(int(self.config.breaker.cooldown_seconds))
            return GatewayError(
                503,
                f"every target is cooling down after failures ({summary})",
                "service_unavailable",
                "providers_unavailable",
                {"Retry-After": cooldown},
            )
        if kinds <= {"upstream_timeout", "circuit_open"}:
            return GatewayError(
                504, f"every target timed out ({summary})", "upstream_error", "upstream_timeout"
            )
        return GatewayError(
            502, f"every target failed ({summary})", "upstream_error", "all_targets_failed"
        )

    async def _complete(
        self, call: Call, resolution: Resolution, fingerprint: str | None
    ) -> Response:
        async def attempt(provider: Provider, target: Target) -> tuple[dict[str, Any], Usage]:
            return await provider.complete(call.body, target.model)

        try:
            target, (data, usage) = await self._try_targets(call, resolution, attempt)
        except GatewayError as err:
            self._finish_failure(call, err)
            raise
        if usage.estimated:
            usage = Usage(
                input_tokens=estimate_tokens(_content_chars(call.body["messages"])),
                output_tokens=estimate_tokens(
                    _content_chars([c.get("message") or {} for c in data.get("choices", [])])
                ),
                estimated=True,
            )
        cost = self.prices.cost(target.provider, target.model, usage)
        self._finish(call, target, status=200, outcome="ok", usage=usage, cost=cost)
        if call.sampled:
            answer = "".join(
                str((choice.get("message") or {}).get("content") or "")
                for choice in data.get("choices", [])
            )
            self._keep_sample(call, target, answer)
        if fingerprint is not None:
            self.cache.put(call.key.key_id, fingerprint, data, target.provider, target.model, usage)
        return JSONResponse(data, headers=self._headers(call, target, cost=cost, cache="miss"))

    def _from_cache(self, call: Call, hit: CachedResponse) -> Response:
        target = Target(provider=hit.provider, model=hit.model)
        self.metrics.cache_hits.inc()
        self._finish(
            call, target, status=200, outcome="ok", usage=hit.usage, cost=0.0, cache_hit=True
        )
        return JSONResponse(hit.body, headers=self._headers(call, target, cost=0.0, cache="hit"))

    async def _stream(self, call: Call, resolution: Resolution) -> Response:
        wants_usage = stream_wants_usage(call.body)

        async def attempt(provider: Provider, target: Target) -> UpstreamStream:
            return await provider.open_stream(
                call.body, target.model, wants_usage, capture=call.sampled
            )

        try:
            target, upstream = await self._try_targets(call, resolution, attempt)
        except GatewayError as err:
            self._finish_failure(call, err)
            raise
        state = _StreamState()

        async def body() -> AsyncIterator[bytes]:
            try:
                for chunk in upstream.first_chunks:
                    if state.first_sent is None:
                        state.first_sent = time.perf_counter()
                    yield chunk
                async for chunk in upstream.rest():
                    yield chunk
                state.completed = True
            except ProviderError as err:
                state.error = err
                payload = error_body(err.message, "upstream_error", err.kind)
                yield f"data: {json.dumps(payload)}\n\n".encode()

        async def on_close() -> None:
            if state.closed:
                return
            state.closed = True
            try:
                await upstream.aclose()
            finally:
                try:
                    self._finish_stream(call, target, upstream, state)
                finally:
                    self._release_slot()

        return _ClosingStreamResponse(
            body(),
            on_close,
            media_type="text/event-stream",
            headers={
                **self._headers(call, target, cost=None, cache="miss"),
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    def _finish_stream(
        self, call: Call, target: Target, upstream: UpstreamStream, state: _StreamState
    ) -> None:
        usage = upstream.usage
        if usage is None:
            usage = Usage(
                input_tokens=estimate_tokens(_content_chars(call.body["messages"])),
                output_tokens=estimate_tokens(upstream.output_chars),
                estimated=True,
            )
        if state.completed:
            outcome, error_type = "ok", None
        elif state.error is not None:
            outcome, error_type = "stream_error", state.error.kind
            if state.error.counts_against_provider:
                self.breaker.failure(target.provider, call.attempt_started)
        else:
            outcome, error_type = "client_cancelled", None
        ttft = (state.first_sent - call.started) if state.first_sent else None
        cost = self.prices.cost(target.provider, target.model, usage)
        self._finish(
            call,
            target,
            status=200,
            outcome=outcome,
            usage=usage,
            cost=cost,
            ttft=ttft,
            error_type=error_type,
        )
        if call.sampled and outcome == "ok":
            self._keep_sample(call, target, "".join(upstream.captured))

    def _keep_sample(self, call: Call, target: Target, answer: str) -> None:
        """Keep a sampled request's content, redacted and cut to size, for evaluation."""
        limit = self.settings.sample_max_chars
        messages, hits = redact_messages(call.body["messages"])
        text = json.dumps(messages, ensure_ascii=False)
        answer, more = redact_text(answer)
        truncated = len(text) > limit or len(answer) > limit
        self.ledger.record_sample(
            Sample(
                request_id=call.request_id,
                ts=call.ts,
                key_id=call.key.key_id,
                team=call.key.team,
                task=call.task,
                session=call.session,
                route=call.route,
                provider=target.provider,
                model=target.model,
                outcome="ok",
                messages=text[:limit],
                response=answer[:limit],
                redactions=hits + more,
                truncated=truncated,
            )
        )
        self.metrics.samples_kept.inc()

    # ---- accounting ------------------------------------------------------------------

    def _headers(
        self, call: Call, target: Target, cost: float | None, cache: str
    ) -> dict[str, str]:
        headers = {
            "X-Switchyard-Request-Id": call.request_id,
            "X-Switchyard-Route": call.route,
            "X-Switchyard-Provider": target.provider,
            "X-Switchyard-Model": target.model,
            "X-Switchyard-Fallbacks": str(call.fallbacks),
            "X-Switchyard-Cache": cache,
            "X-Switchyard-Policy-Version": self.policy_version,
        }
        if call.arm:
            headers["X-Switchyard-Arm"] = call.arm
        if cost is not None:
            headers["X-Switchyard-Cost-Usd"] = f"{cost:.8f}"
        return headers

    def _finish_failure(self, call: Call, err: GatewayError) -> None:
        target = call.last_target or Target(provider="none", model="none")
        self._finish(
            call,
            target,
            status=err.status,
            outcome="error",
            usage=Usage(),
            cost=0.0,
            error_type=err.code,
        )

    def _finish(
        self,
        call: Call,
        target: Target,
        *,
        status: int,
        outcome: str,
        usage: Usage,
        cost: float,
        ttft: float | None = None,
        error_type: str | None = None,
        cache_hit: bool = False,
    ) -> None:
        latency = time.perf_counter() - call.started
        until = ttft if (call.stream and ttft is not None) else latency
        overhead = max(0.0, until - call.upstream_seconds - call.sleep_seconds)
        record = RequestRecord(
            request_id=call.request_id,
            ts=call.ts,
            key_id=call.key.key_id,
            team=call.key.team,
            task=call.task,
            route=call.route,
            provider=target.provider,
            model=target.model,
            status=status,
            outcome=outcome,
            stream=call.stream,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            usage_estimated=usage.estimated,
            cost_usd=cost,
            latency_ms=round(latency * 1000, 3),
            ttft_ms=round(ttft * 1000, 3) if ttft is not None else None,
            upstream_ms=round(call.upstream_seconds * 1000, 3),
            overhead_ms=round(overhead * 1000, 3),
            cache_hit=cache_hit,
            fallbacks=call.fallbacks,
            policy_version=self.policy_version,
            prompt_hash=call.prompt_hash,
            error_type=error_type,
            replica_id=self.settings.replica_id,
            session=call.session,
            arm=call.arm,
            policy=call.policy,
            planned=call.planned,
        )
        shadow = call.shadow_target
        if shadow is not None:
            record.shadow_policy = call.shadow_policy
            record.shadow_target = shadow.ref
            # What the shadow's pick would have cost for the same tokens: an estimate, since
            # another model's answer would not be the same length.
            record.shadow_cost_usd = (
                0.0 if cache_hit else self.prices.cost(shadow.provider, shadow.model, usage)
            )
        self.account(record, latency=latency, ttft=ttft, overhead=overhead)
        if call.arm and not cache_hit:
            seen = self.canaries.observe(
                call.route, call.arm, failed=status >= 500, latency=latency, cost=cost
            )
            if seen is not None:
                self.metrics.canary_switched_off.labels(call.route).inc()
                self.metrics.canary_active.labels(call.route).set(0)
                self._in_background(
                    self.store.append_audit("gateway", "canary.switch_off", call.route, seen),
                    "recording a canary switched off",
                )

    def account(
        self,
        record: RequestRecord,
        *,
        latency: float | None,
        ttft: float | None = None,
        overhead: float | None = None,
    ) -> None:
        """Write a finished request to the ledger and request log, and count it in metrics.
        latency is None for a batched request, whose hours in a provider's queue would
        swamp the latency histograms."""
        self.ledger.record(record)
        self.request_log.record(record)

        m = self.metrics
        outcome, provider, model = record.outcome, record.provider, record.model
        m.requests.labels(record.route, provider, model, outcome).inc()
        if record.shadow_policy:
            agrees = "yes" if record.shadow_target == record.planned else "no"
            m.shadow_picks.labels(record.route, record.shadow_policy, agrees).inc()
        if record.arm:
            m.canary_requests.labels(record.route, record.arm, outcome).inc()
        task = self.task_labels(record.task)
        m.task_requests.labels(task, outcome).inc()
        if latency is not None:
            m.latency.labels(record.route, outcome).observe(latency)
            m.task_latency.labels(task).observe(latency)
        if ttft is not None:
            m.ttft.labels(record.route).observe(ttft)
        if outcome == "ok" and not record.cache_hit and overhead is not None:
            m.overhead.observe(overhead)
        if not record.cache_hit:
            m.tokens.labels(provider, model, "input").inc(record.input_tokens)
            m.tokens.labels(provider, model, "output").inc(record.output_tokens)
            m.task_tokens.labels(task, "input").inc(record.input_tokens)
            m.task_tokens.labels(task, "output").inc(record.output_tokens)
            if record.cost_usd > 0:
                m.cost.labels(provider, model).inc(record.cost_usd)
                m.task_cost.labels(task).inc(record.cost_usd)
