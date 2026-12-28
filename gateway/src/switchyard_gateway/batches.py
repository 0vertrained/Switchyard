"""Batches: many requests sent together to a provider's batch API, for a lower price.

    POST   /v1/batches        send a batch: one model, up to max_batch_requests requests
    GET    /v1/batches/{id}   its progress, and once it has ended, every request's result
    DELETE /v1/batches/{id}   delete its requests and results at the provider, once read

A batch is checked the way a chat request is, in the same order: concurrency cap, key, body
size and shape, model, price, the key's allowlist, rate limit (the batch counts as one
request), then budget. A batch goes to one model and never falls back, so the model is a
provider/model or a route with one target, and that provider must have a batch API.

The budget check is stricter than a chat request's, because a batch commits to many calls at
once: the batch's worst case (every answer the full max_tokens, at batch prices) must fit in
what is left of the key's day, and under max_cost_usd if the caller set one. That worst case
stays reserved against the key's budget until the real cost is counted.

The gateway keeps no prompt or answer text for a batch. The provider holds the results (for
29 days at Anthropic) and the gateway reads them again on each GET. Each result reaches the
ledger and the request log exactly once, as a request of its own carrying the batch's id,
at batch prices, on the day it is counted. Every replica also checks open batches every few
minutes, so a batch's cost is counted even if its caller never comes back. Content samples
are not kept for batched requests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import uuid
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import Target
from .limits import seconds_until_utc_midnight
from .models import ChatRequest
from .providers import BatchProvider, BatchResult, ProviderError
from .records import BatchRecord, KeyRecord, RequestRecord, Usage, utcnow
from .redact import redact_messages
from .routing import UnknownModel, is_allowed, resolve
from .service import Gateway, GatewayError, read_body, session_tag, task_tag
from .store import StoreUnavailable

log = logging.getLogger(__name__)

_ID = r"^[A-Za-z0-9_.:-]{1,128}$"


class BatchItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    custom_id: str = Field(pattern=_ID)
    # A chat completions request without its model: the batch names one model for all.
    body: dict[str, Any]


class BatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1, max_length=200)
    requests: list[BatchItem] = Field(min_length=1)
    max_cost_usd: float | None = Field(default=None, gt=0)
    idempotency_key: str | None = Field(default=None, pattern=_ID)


def input_ceiling(messages: list[dict[str, Any]]) -> int:
    """Input tokens to reserve for: one per two and a half characters of the messages as
    JSON. Ensemble's code-heavy judge prompts run about 2.9 characters a token and English
    about 4, so this stays on the high side of the bill."""
    chars = len(json.dumps(messages, ensure_ascii=False))
    return max(1, math.ceil(chars / 2.5))


class Batches:
    def __init__(self, gateway: Gateway) -> None:
        self.gw = gateway

    # ---- the routes ------------------------------------------------------------------

    async def submit(self, request: Request) -> Response:
        return await self._guarded(self._submit, request)

    async def get(self, request: Request, batch_id: str) -> Response:
        return await self._guarded(self._get, request, batch_id)

    async def delete(self, request: Request, batch_id: str) -> Response:
        return await self._guarded(self._delete, request, batch_id)

    async def _guarded(self, handler: Any, request: Request, *args: Any) -> Response:
        request_id = "req_" + uuid.uuid4().hex
        try:
            self.gw._acquire_slot()
        except GatewayError as err:
            return err.response(request_id)
        try:
            return await handler(request, *args)
        except GatewayError as err:
            return err.response(request_id)
        except StoreUnavailable:
            return _unavailable(
                "the gateway's database is unavailable; try again shortly"
            ).response(request_id)
        finally:
            self.gw._release_slot()

    # ---- sending ---------------------------------------------------------------------

    async def _submit(self, request: Request) -> Response:
        gw = self.gw
        key = await gw.authenticate(request.headers.get("authorization"))
        raw = await read_body(request, gw.settings.max_batch_bytes)
        try:
            spec = BatchRequest.model_validate_json(raw)
        except ValidationError as exc:
            raise _invalid(_first_error(exc)) from None
        if len(spec.requests) > gw.settings.max_batch_requests:
            raise _invalid(f"a batch holds at most {gw.settings.max_batch_requests} requests")
        ids = [item.custom_id for item in spec.requests]
        if len(set(ids)) != len(ids):
            raise _invalid("every request in a batch needs its own custom_id")

        route, target, provider = self._target(spec.model)
        self._admit(key, spec.model, target)

        if spec.idempotency_key:
            existing = await gw.store.find_batch(key.key_id, spec.idempotency_key)
            if existing is not None:
                return JSONResponse(_view(existing))

        bodies: list[dict[str, Any]] = []
        items: list[dict[str, Any]] = []
        worst = Usage()
        for item in spec.requests:
            body = {**item.body, "model": spec.model}
            try:
                parsed = ChatRequest.model_validate(body)
            except ValidationError as exc:
                raise _invalid(f"request {item.custom_id}: {_first_error(exc)}") from None
            if parsed.stream:
                raise _invalid(f"request {item.custom_id}: a batched request cannot stream")
            if key.redact:
                body["messages"], hits = redact_messages(body["messages"])
                if hits:
                    gw.metrics.redactions.inc(hits)
            bodies.append(body)
            items.append(
                {
                    "custom_id": item.custom_id,
                    "prompt_hash": "" if key.sensitive else gw._prompt_hash(body["messages"]),
                }
            )
            worst.input_tokens += input_ceiling(body["messages"])
            worst.output_tokens += provider.answer_limit(body)
        estimate = round(
            gw.prices.cost(target.provider, target.model, worst) * provider.batch_price_factor, 8
        )
        if spec.max_cost_usd is not None and estimate > spec.max_cost_usd:
            raise GatewayError(
                400,
                f"this batch could cost up to ${estimate:.4f}, more than max_cost_usd "
                f"(${spec.max_cost_usd:.4f})",
                "invalid_request_error",
                "over_max_cost",
            )
        budget = key.daily_budget_usd
        if budget is not None:
            left = budget - gw.budgets.committed(key.key_id)
            if estimate > left:
                gw.metrics.rejected.labels("budget").inc()
                raise GatewayError(
                    429,
                    f"this batch could cost up to ${estimate:.4f}, more than the "
                    f"${max(left, 0.0):.4f} left in this key's daily budget",
                    "rate_limit_error",
                    "budget_exceeded",
                    {"Retry-After": str(seconds_until_utc_midnight())},
                )

        # Held from here, before anything is awaited: two batches sent in the same moment must not
        # both fit in what only one of them can use.
        with gw.budgets.holding(key.key_id, estimate):
            try:
                provider_batch_id = await provider.submit_batch(target.model, bodies)
            except ProviderError as err:
                raise _provider_failed(target.provider, err, "take the batch") from None
            record = BatchRecord(
                batch_id="batch_" + uuid.uuid4().hex,
                ts=utcnow(),
                key_id=key.key_id,
                team=key.team,
                task=task_tag(request.headers.get("x-switchyard-task")),
                session=session_tag(request.headers.get("x-switchyard-session")),
                route=route,
                provider=target.provider,
                model=target.model,
                provider_batch_id=provider_batch_id,
                idempotency_key=spec.idempotency_key or "",
                items=items,
                estimate_usd=estimate,
            )
            try:
                await gw.store.create_batch(record)
            except Exception as exc:  # whatever the reason, such as a twin sent at the same moment
                # A batch the gateway cannot remember is a batch it cannot bill, so stop it.
                log.error("could not record batch %s, cancelling it: %s", provider_batch_id, exc)
                try:
                    await provider.cancel_batch(provider_batch_id)
                except ProviderError:
                    log.exception("could not cancel unrecorded batch %s", provider_batch_id)
                raise _unavailable("the batch could not be recorded, so it was cancelled") from None
            gw.budgets.reserve(key.key_id, estimate)
        gw.metrics.batches.labels(target.provider, "submitted").inc()
        return JSONResponse(_view(record))

    def _target(self, model: str) -> tuple[str, Target, BatchProvider]:
        gw = self.gw
        try:
            resolution = resolve(gw.config, model)
        except UnknownModel:
            gw.metrics.rejected.labels("unknown_model").inc()
            raise GatewayError(
                404,
                f"model {model!r} is not a route or provider/model on this gateway",
                "not_found_error",
                "model_not_found",
            ) from None
        if len(resolution.targets) != 1:
            raise _invalid(
                "a batch goes to one model and cannot fall back: name a provider/model, "
                "or a route with one target"
            )
        target = resolution.targets[0]
        provider = gw.providers[target.provider]
        if not isinstance(provider, BatchProvider):
            raise GatewayError(
                400,
                f"{target.provider!r} has no batch API on this gateway",
                "invalid_request_error",
                "batch_not_supported",
            )
        return resolution.route, target, provider

    def _admit(self, key: KeyRecord, model: str, target: Target) -> None:
        gw = self.gw
        if not gw.prices.known(target.provider, target.model):
            gw.metrics.rejected.labels("model_not_priced").inc()
            raise GatewayError(
                403,
                f"{target.ref!r} has no price on this gateway, so it cannot be called",
                "permission_error",
                "model_not_priced",
            )
        if not is_allowed(key.allowed_models, model):
            gw.metrics.rejected.labels("model_not_allowed").inc()
            raise GatewayError(
                403, f"this key may not use {model!r}", "permission_error", "model_not_allowed"
            )
        self._rate_limit(key)
        if not gw.budgets.allows(key.key_id, key.daily_budget_usd):
            gw.metrics.rejected.labels("budget").inc()
            raise GatewayError(
                429,
                "this key has spent its daily budget",
                "rate_limit_error",
                "budget_exceeded",
                {"Retry-After": str(seconds_until_utc_midnight())},
            )

    def _rate_limit(self, key: KeyRecord) -> None:
        allowed, retry_after = self.gw.limiter.check(key.key_id, key.rpm)
        if not allowed:
            self.gw.metrics.rejected.labels("rate_limit").inc()
            raise GatewayError(
                429,
                f"rate limit of {key.rpm} requests per minute reached",
                "rate_limit_error",
                "rate_limit_exceeded",
                {"Retry-After": str(int(retry_after))},
            )

    # ---- reading -----------------------------------------------------------------------

    async def _owned(self, request: Request, batch_id: str) -> BatchRecord:
        key = await self.gw.authenticate(request.headers.get("authorization"))
        self._rate_limit(key)
        record = await self.gw.store.get_batch(batch_id)
        if record is None or record.key_id != key.key_id:
            # Another key's batch is not found, rather than forbidden: ids are not a secret
            # to guard, but neither is it this key's business which ones exist.
            raise GatewayError(404, "no such batch", "not_found_error", "batch_not_found")
        return record

    def _provider(self, record: BatchRecord) -> BatchProvider:
        provider = self.gw.providers.get(record.provider)
        if not isinstance(provider, BatchProvider):
            raise _unavailable(f"provider {record.provider!r} is no longer configured")
        return provider

    async def _get(self, request: Request, batch_id: str) -> Response:
        record = await self._owned(request, batch_id)
        if record.deleted:
            return JSONResponse({**_view(record), "status": "deleted"})
        provider = self._provider(record)
        try:
            status = await provider.batch_status(record.provider_batch_id)
        except ProviderError as err:
            raise _provider_failed(record.provider, err, "report on the batch") from None
        if status.status != "ended":
            return JSONResponse({**_view(record), "status": "in_progress", "counts": status.counts})
        results, total = await self.settle(record, provider)
        return JSONResponse(
            {
                **_view(record),
                "status": "ended",
                "counts": status.counts,
                "cost_usd": total,
                "results": results,
            }
        )

    async def _delete(self, request: Request, batch_id: str) -> Response:
        record = await self._owned(request, batch_id)
        if not record.deleted:
            if record.status != "accounted":
                raise GatewayError(
                    409,
                    "read the batch's results before deleting it, so its cost is counted",
                    "invalid_request_error",
                    "batch_not_counted",
                )
            try:
                await self._provider(record).delete_batch(record.provider_batch_id)
            except ProviderError as err:
                raise _provider_failed(record.provider, err, "delete the batch") from None
            await self.gw.store.mark_batch_deleted(record.batch_id)
        return JSONResponse({"id": record.batch_id, "object": "batch", "deleted": True})

    # ---- counting ----------------------------------------------------------------------

    async def settle(
        self, record: BatchRecord, provider: BatchProvider
    ) -> tuple[list[dict[str, Any]], float]:
        """Read an ended batch's results and, the first time any replica does, count them."""
        try:
            raw = await provider.batch_results(record.provider_batch_id)
        except ProviderError as err:
            raise _provider_failed(record.provider, err, "send the batch's results") from None
        now = utcnow()
        latency_ms = round((now - record.ts).total_seconds() * 1000, 3)
        factor = provider.batch_price_factor
        results: list[dict[str, Any]] = []
        records: list[RequestRecord] = []
        for position, item in enumerate(record.items):
            result = raw.get(position) or BatchResult(
                ok=False, error="the provider sent no result", error_type="batch_missing"
            )
            cost = 0.0
            if result.ok:
                full = self.gw.prices.cost(record.provider, record.model, result.usage)
                cost = round(full * factor, 8)
            results.append(
                {
                    "custom_id": item["custom_id"],
                    "ok": result.ok,
                    "response": result.body,
                    "cost_usd": cost,
                    "error": None
                    if result.ok
                    else {"message": result.error, "type": result.error_type},
                }
            )
            records.append(
                RequestRecord(
                    request_id="req_" + uuid.uuid4().hex,
                    ts=now,
                    key_id=record.key_id,
                    team=record.team,
                    task=record.task,
                    route=record.route,
                    provider=record.provider,
                    model=record.model,
                    status=200 if result.ok else 502,
                    outcome="ok" if result.ok else "error",
                    stream=False,
                    session=record.session,
                    input_tokens=result.usage.input_tokens,
                    output_tokens=result.usage.output_tokens,
                    usage_estimated=result.usage.estimated,
                    cost_usd=cost,
                    latency_ms=latency_ms,
                    policy_version=self.gw.policy_version,
                    prompt_hash=item.get("prompt_hash", ""),
                    error_type=None if result.ok else result.error_type,
                    replica_id=self.gw.settings.replica_id,
                    batch_id=record.batch_id,
                )
            )
        total = round(sum(r.cost_usd for r in records), 8)
        if await self.gw.store.account_batch(record.batch_id, total, now):
            self.gw.budgets.release(record.key_id, record.estimate_usd)
            for row in records:
                self.gw.account(row, latency=None)
            self.gw.metrics.batches.labels(record.provider, "counted").inc()
            log.info(
                "counted batch %s: %d requests, $%.4f (reserved $%.4f)",
                record.batch_id,
                len(records),
                total,
                record.estimate_usd,
            )
        return results, total

    async def sweep(self) -> int:
        """Count every open batch that has ended. Returns how many this call counted."""
        counted = 0
        for record in await self.gw.store.open_batches():
            provider = self.gw.providers.get(record.provider)
            if not isinstance(provider, BatchProvider):
                continue
            try:
                status = await provider.batch_status(record.provider_batch_id)
                if status.status == "ended":
                    await self.settle(record, provider)
                    counted += 1
            except Exception as exc:  # one bad batch must not stop the others being counted
                log.warning("could not check batch %s: %s", record.batch_id, exc)
        return counted

    async def run(self, every: float) -> None:
        while True:
            await asyncio.sleep(every)
            try:
                await self.sweep()
            except StoreUnavailable:
                pass
            except Exception:
                log.exception("batch sweep failed")


def _view(record: BatchRecord) -> dict[str, Any]:
    return {
        "id": record.batch_id,
        "object": "batch",
        "model": f"{record.provider}/{record.model}",
        "route": record.route,
        "requests": len(record.items),
        "estimate_usd": record.estimate_usd,
        "created_at": record.ts.isoformat(),
        "status": "submitted",
    }


def _first_error(exc: ValidationError) -> str:
    first = exc.errors()[0]
    where = ".".join(str(p) for p in first.get("loc", ()))
    return f"invalid request: {where}: {first.get('msg', 'invalid value')}"


def _invalid(message: str) -> Exception:
    return GatewayError(400, message, "invalid_request_error", "invalid_request")


def _unavailable(message: str) -> Exception:
    return GatewayError(
        503, message, "service_unavailable", "batch_unavailable", {"Retry-After": "30"}
    )


def _provider_failed(provider: str, err: ProviderError, doing: str) -> Exception:
    if err.kind == "unsupported_request":
        return GatewayError(400, err.message, "invalid_request_error", "unsupported_request")
    if err.kind == "invalid_request":
        # The caller's own request was at fault, so the provider's reason is theirs to see.
        return GatewayError(400, err.message, "invalid_request_error", "invalid_request")
    log.warning("provider %s did not %s: %s", provider, doing, err.message)
    return GatewayError(
        502, f"{provider} did not {doing} ({err.kind})", "upstream_error", "batch_upstream_error"
    )
