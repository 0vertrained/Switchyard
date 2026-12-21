"""Calls to the models under test, through the Switchyard gateway.

Going through the gateway is the point: every eval call is in the ledger under the run's
session and the suite's task, the eval key's daily budget is a second stop behind the run's
own cap, and the gateway's fallbacks and breakers are what they will be in production.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx


@dataclass(frozen=True)
class Reply:
    text: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: float
    provider: str
    model: str
    # The tools the reply asked to call, by name, when it called any.
    tool_calls: tuple[str, ...] = ()


class ModelError(Exception):
    """A call that failed. retryable: worth asking again later (rate limits, outages)."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


class Models(Protocol):
    async def complete(
        self,
        model: str,
        messages: list[dict[str, str]],
        *,
        task: str,
        session: str,
        max_tokens: int | None = None,
    ) -> Reply: ...


@dataclass(frozen=True)
class BatchReply:
    custom_id: str
    ok: bool
    text: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    error: str = ""


@dataclass(frozen=True)
class BatchState:
    batch_id: str
    # submitted or in_progress while it runs, then ended (with replies), or deleted
    status: str
    estimate_usd: float = 0.0
    replies: tuple[BatchReply, ...] = ()


class Batches(Protocol):
    """Many calls sent at once to a provider's batch API, through the gateway."""

    async def submit_batch(
        self,
        model: str,
        requests: list[tuple[str, list[dict[str, str]]]],
        *,
        task: str,
        session: str,
        idempotency_key: str,
        max_cost_usd: float,
    ) -> BatchState: ...

    async def batch(self, batch_id: str) -> BatchState: ...

    async def delete_batch(self, batch_id: str) -> None: ...


class Gateway:
    """The models, as Switchyard serves them."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        *,
        max_tokens: int = 4096,
        timeout: float = 1800.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("SWITCHYARD_EVALS_URL", "")).rstrip("/")
        key = api_key or os.environ.get("SWITCHYARD_EVALS_KEY", "")
        if not self.base_url or not key:
            raise RuntimeError("Set SWITCHYARD_EVALS_URL (up to /v1) and SWITCHYARD_EVALS_KEY.")
        self.max_tokens = max_tokens
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {key}"},
            timeout=httpx.Timeout(timeout, connect=10.0),
            transport=transport,
        )

    async def complete(
        self,
        model: str,
        messages: list[dict[str, str]],
        *,
        task: str,
        session: str,
        max_tokens: int | None = None,
    ) -> Reply:
        """max_tokens is the longest answer to ask for; by default, the client's own (a
        judgment's length), which is far too short for an answer to a real request."""
        started = time.perf_counter()
        body = {"model": model, "messages": messages, "max_tokens": max_tokens or self.max_tokens}
        try:
            response = await self._client.post(
                f"{self.base_url}/chat/completions",
                json=body,
                headers={"X-Switchyard-Task": task, "X-Switchyard-Session": session},
            )
        except httpx.HTTPError as exc:
            raise ModelError(f"the gateway could not be reached: {exc}", retryable=True) from exc
        latency_ms = (time.perf_counter() - started) * 1000
        _check(response)
        data = response.json()
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        usage = data.get("usage") or {}
        calls = message.get("tool_calls") or []
        return Reply(
            text=str(message.get("content") or ""),
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
            cost_usd=float(response.headers.get("X-Switchyard-Cost-Usd") or 0.0),
            latency_ms=latency_ms,
            provider=response.headers.get("X-Switchyard-Provider", ""),
            model=response.headers.get("X-Switchyard-Model", model),
            tool_calls=tuple(
                str((c.get("function") or {}).get("name") or "?")
                for c in calls
                if isinstance(c, dict)
            ),
        )

    async def submit_batch(
        self,
        model: str,
        requests: list[tuple[str, list[dict[str, str]]]],
        *,
        task: str,
        session: str,
        idempotency_key: str,
        max_cost_usd: float,
    ) -> BatchState:
        body = {
            "model": model,
            "requests": [
                {"custom_id": cid, "body": {"messages": msgs, "max_tokens": self.max_tokens}}
                for cid, msgs in requests
            ],
            "idempotency_key": idempotency_key,
            "max_cost_usd": max_cost_usd,
        }
        response = await self._send(
            "POST",
            "/batches",
            json=body,
            headers={"X-Switchyard-Task": task, "X-Switchyard-Session": session},
        )
        return _batch_state(response.json())

    async def batch(self, batch_id: str) -> BatchState:
        return _batch_state((await self._send("GET", f"/batches/{batch_id}")).json())

    async def delete_batch(self, batch_id: str) -> None:
        await self._send("DELETE", f"/batches/{batch_id}")

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._client.request(method, f"{self.base_url}{path}", **kwargs)
        except httpx.HTTPError as exc:
            raise ModelError(f"the gateway could not be reached: {exc}", retryable=True) from exc
        _check(response)
        return response

    async def aclose(self) -> None:
        await self._client.aclose()


def _check(response: httpx.Response) -> None:
    if response.status_code == 200:
        return
    detail = _error_text(response)
    # A spent budget or a model the key may not call will not change by asking again.
    retryable = response.status_code in (408, 409, 502, 503, 504) or (
        response.status_code == 429 and "budget" not in detail.lower()
    )
    raise ModelError(f"HTTP {response.status_code}: {detail}", retryable=retryable)


def _batch_state(data: dict[str, Any]) -> BatchState:
    replies = []
    for result in data.get("results") or []:
        body = result.get("response") or {}
        choice = (body.get("choices") or [{}])[0]
        usage = body.get("usage") or {}
        error = result.get("error") or {}
        replies.append(
            BatchReply(
                custom_id=str(result.get("custom_id") or ""),
                ok=bool(result.get("ok")),
                text=str((choice.get("message") or {}).get("content") or ""),
                input_tokens=int(usage.get("prompt_tokens") or 0),
                output_tokens=int(usage.get("completion_tokens") or 0),
                cost_usd=float(result.get("cost_usd") or 0.0),
                error=str(error.get("message") or ""),
            )
        )
    return BatchState(
        batch_id=str(data.get("id") or ""),
        status=str(data.get("status") or ""),
        estimate_usd=float(data.get("estimate_usd") or 0.0),
        replies=tuple(replies),
    )


def _error_text(response: httpx.Response) -> str:
    try:
        data: Any = response.json()
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
    except ValueError:
        pass
    return " ".join(response.text.split())[:300]
