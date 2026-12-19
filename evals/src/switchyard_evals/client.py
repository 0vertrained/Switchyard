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


class ModelError(Exception):
    """A call that failed. retryable: worth asking again later (rate limits, outages)."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


class Models(Protocol):
    async def complete(
        self, model: str, messages: list[dict[str, str]], *, task: str, session: str
    ) -> Reply: ...


class Gateway:
    """The models, as Switchyard serves them."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        *,
        max_tokens: int = 4096,
        timeout: float = 600.0,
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
        self, model: str, messages: list[dict[str, str]], *, task: str, session: str
    ) -> Reply:
        started = time.perf_counter()
        try:
            response = await self._client.post(
                f"{self.base_url}/chat/completions",
                json={"model": model, "messages": messages, "max_tokens": self.max_tokens},
                headers={"X-Switchyard-Task": task, "X-Switchyard-Session": session},
            )
        except httpx.HTTPError as exc:
            raise ModelError(f"the gateway could not be reached: {exc}", retryable=True) from exc
        latency_ms = (time.perf_counter() - started) * 1000
        if response.status_code != 200:
            detail = _error_text(response)
            # A spent budget or a model the key may not call will not change by asking again.
            retryable = response.status_code in (408, 409, 502, 503, 504) or (
                response.status_code == 429 and "budget" not in detail.lower()
            )
            raise ModelError(f"HTTP {response.status_code}: {detail}", retryable=retryable)
        data = response.json()
        choice = (data.get("choices") or [{}])[0]
        usage = data.get("usage") or {}
        return Reply(
            text=str((choice.get("message") or {}).get("content") or ""),
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
            cost_usd=float(response.headers.get("X-Switchyard-Cost-Usd") or 0.0),
            latency_ms=latency_ms,
            provider=response.headers.get("X-Switchyard-Provider", ""),
            model=response.headers.get("X-Switchyard-Model", model),
        )

    async def aclose(self) -> None:
        await self._client.aclose()


def _error_text(response: httpx.Response) -> str:
    try:
        data: Any = response.json()
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
    except ValueError:
        pass
    return " ".join(response.text.split())[:300]
