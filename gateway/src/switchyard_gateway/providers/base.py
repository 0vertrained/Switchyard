"""What every provider adapter provides, and how upstream failures are classified."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

import httpx

from ..config import ProviderConfig
from ..records import Usage


class ProviderError(Exception):
    """An upstream call failed.

    ``retryable``: the same target may succeed if tried again (429, 5xx, timeouts).
    ``fallback``: the next target in the route may succeed. False only for errors that
    are the caller's fault, such as a malformed request, which would fail everywhere.
    ``counts_against_provider``: whether the failure should trip the circuit breaker.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str,
        status: int | None = None,
        retryable: bool = False,
        fallback: bool = True,
        counts_against_provider: bool = True,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.status = status
        self.retryable = retryable
        self.fallback = fallback
        self.counts_against_provider = counts_against_provider
        self.retry_after = retry_after


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def error_from_response(response: httpx.Response, body: bytes) -> ProviderError:
    status = response.status_code
    detail = body[:500].decode("utf-8", errors="replace")
    message = f"upstream returned {status}: {detail}"
    if status in (408, 409, 429) or status >= 500:
        kind = "upstream_rate_limited" if status == 429 else "upstream_unavailable"
        return ProviderError(
            message, kind=kind, status=status, retryable=True, retry_after=_retry_after(response)
        )
    if status in (401, 403, 404):
        return ProviderError(message, kind="upstream_misconfigured", status=status)
    return ProviderError(
        message,
        kind="invalid_request",
        status=status,
        fallback=False,
        counts_against_provider=False,
    )


def error_from_exception(exc: BaseException) -> ProviderError:
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        # Not retried on the same target: a provider that just timed out will most likely
        # time out again, and the caller has already waited once. Fall back instead.
        return ProviderError(f"upstream timed out: {exc!r}", kind="upstream_timeout")
    return ProviderError(
        f"upstream unreachable: {exc!r}", kind="upstream_unreachable", retryable=True
    )


class UpstreamStream(Protocol):
    """A stream that has already produced its first chunk.

    ``first_chunks`` are SSE frames read while waiting for the first token. ``rest()``
    yields the remaining frames. ``usage`` is filled in by the time ``rest()`` ends.
    ``captured`` holds the answer's text, but only when the stream was opened with capture
    on, for a request whose content is being sampled.
    """

    first_chunks: list[bytes]
    usage: Usage | None
    output_chars: int
    captured: list[str]

    def rest(self) -> AsyncIterator[bytes]: ...

    async def aclose(self) -> None: ...


class Provider(Protocol):
    name: str
    config: ProviderConfig

    async def complete(self, body: dict[str, Any], model: str) -> tuple[dict[str, Any], Usage]: ...

    async def open_stream(
        self, body: dict[str, Any], model: str, client_wants_usage: bool, capture: bool = False
    ) -> UpstreamStream: ...

    async def aclose(self) -> None: ...


@dataclass(slots=True)
class BatchStatus:
    """Where a provider's batch is: "in_progress" (or canceling) until every request has a
    result, then "ended". counts holds the provider's own tallies."""

    status: str
    counts: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class BatchResult:
    """One request's result, in OpenAI chat format when it succeeded. Requests that errored,
    were canceled or expired have no body and are not billed."""

    ok: bool
    body: dict[str, Any] | None = None
    usage: Usage = field(default_factory=Usage)
    error: str = ""
    error_type: str = ""


@runtime_checkable
class BatchProvider(Protocol):
    """A provider with a batch API: requests answered within hours at a lower price."""

    # What a batched token costs as a share of the same token sent alone.
    batch_price_factor: float

    def answer_limit(self, body: dict[str, Any]) -> int:
        """The most tokens the provider will be asked to write for this request."""
        ...

    async def submit_batch(self, model: str, bodies: list[dict[str, Any]]) -> str:
        """Send the requests, in order, and return the provider's batch id."""
        ...

    async def batch_status(self, provider_batch_id: str) -> BatchStatus: ...

    async def batch_results(self, provider_batch_id: str) -> dict[int, BatchResult]:
        """Every request's result by its position in the batch as sent."""
        ...

    async def cancel_batch(self, provider_batch_id: str) -> None: ...

    async def delete_batch(self, provider_batch_id: str) -> None: ...


class _Primeable(Protocol):
    async def prime(self) -> None: ...

    async def aclose(self) -> None: ...


async def open_sse[S: _Primeable](
    client: httpx.AsyncClient,
    request: httpx.Request,
    budget_seconds: float,
    make_stream: Callable[[httpx.Response], S],
) -> S:
    """Send a streaming request and read up to its first event, within one time budget.

    Everything that can go wrong before the first token (connect errors, error statuses,
    a slow first token, a stream that ends at once) raises ProviderError here, before any
    byte reaches the client, so the caller can still retry or fall back.
    """
    response: httpx.Response | None = None
    try:
        async with asyncio.timeout(budget_seconds):
            response = await client.send(request, stream=True)
            if response.status_code != 200:
                content = await response.aread()
                raise error_from_response(response, content)
            stream = make_stream(response)
            await stream.prime()
            return stream
    except ProviderError:
        if response is not None:
            await response.aclose()
        raise
    except (TimeoutError, httpx.HTTPError) as exc:
        if response is not None:
            await response.aclose()
        raise error_from_exception(exc) from exc
    except BaseException:
        if response is not None:
            await response.aclose()
        raise
