"""Any provider that speaks the OpenAI chat completions API: OpenAI, OpenRouter, vLLM, Ollama."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..config import ProviderConfig
from ..records import Usage
from .base import ProviderError, error_from_exception, error_from_response, open_sse


def _usage_from(payload: dict[str, Any] | None) -> Usage | None:
    if not payload:
        return None
    return Usage(
        input_tokens=int(payload.get("prompt_tokens") or 0),
        output_tokens=int(payload.get("completion_tokens") or 0),
    )


class _OpenAIStream:
    def __init__(
        self,
        response: httpx.Response,
        client_wants_usage: bool,
        deadline: float,
        capture: bool = False,
    ):
        self._response = response
        self._lines = response.aiter_lines()
        self._client_wants_usage = client_wants_usage
        self._deadline = deadline
        self._capture = capture
        self.first_chunks: list[bytes] = []
        self.usage: Usage | None = None
        self.output_chars = 0
        self.captured: list[str] = []
        self._done = False

    def _frame(self, line: str) -> bytes | None:
        if not line.startswith("data:"):
            return None
        data = line[5:].strip()
        if data == "[DONE]":
            self._done = True
            return b"data: [DONE]\n\n"
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            return f"data: {data}\n\n".encode()
        if isinstance(chunk, dict) and chunk.get("error"):
            raise ProviderError(
                f"upstream stream error: {str(chunk['error'])[:300]}",
                kind="upstream_stream_error",
            )
        usage = _usage_from(chunk.get("usage")) if isinstance(chunk, dict) else None
        if usage is not None:
            self.usage = usage
        choices = chunk.get("choices") if isinstance(chunk, dict) else None
        for choice in choices or []:
            content = (choice.get("delta") or {}).get("content")
            if isinstance(content, str):
                self.output_chars += len(content)
                if self._capture:
                    self.captured.append(content)
        if not choices and usage is not None and not self._client_wants_usage:
            return None
        return f"data: {data}\n\n".encode()

    async def prime(self) -> None:
        """Read until the first event arrives, before anything reaches the client."""
        async for line in self._lines:
            frame = self._frame(line)
            if frame is not None:
                self.first_chunks.append(frame)
                return
        raise ProviderError(
            "upstream closed the stream early", kind="upstream_stream_error", retryable=True
        )

    async def rest(self) -> AsyncIterator[bytes]:
        if self._done:
            return
        try:
            async for line in self._lines:
                if time.monotonic() > self._deadline:
                    raise ProviderError(
                        "stream exceeded its total timeout", kind="upstream_timeout"
                    )
                frame = self._frame(line)
                if frame is not None:
                    yield frame
                if self._done:
                    return
        except httpx.HTTPError as exc:
            raise error_from_exception(exc) from exc
        raise ProviderError(
            "upstream ended the stream before it finished", kind="upstream_stream_error"
        )

    async def aclose(self) -> None:
        await self._response.aclose()


class OpenAICompatProvider:
    def __init__(self, name: str, config: ProviderConfig, client: httpx.AsyncClient):
        self.name = name
        self.config = config
        self._client = client
        api_key = config.api_key()
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    def _request_body(self, body: dict[str, Any], model: str, stream: bool) -> dict[str, Any]:
        payload = dict(body)
        payload["model"] = model
        payload["stream"] = stream
        limit = self.config.max_output_tokens
        if (
            limit
            and payload.get("max_tokens") is None
            and payload.get("max_completion_tokens") is None
        ):
            payload["max_tokens"] = limit
        if stream:
            options = dict(payload.get("stream_options") or {})
            options["include_usage"] = True
            payload["stream_options"] = options
        else:
            payload.pop("stream_options", None)
        return payload

    async def complete(self, body: dict[str, Any], model: str) -> tuple[dict[str, Any], Usage]:
        timeouts = self.config.timeouts
        try:
            async with asyncio.timeout(timeouts.total):
                response = await self._client.post(
                    "/chat/completions",
                    json=self._request_body(body, model, stream=False),
                    headers=self._headers,
                )
        except (TimeoutError, httpx.HTTPError) as exc:
            raise error_from_exception(exc) from exc
        if response.status_code != 200:
            raise error_from_response(response, response.content)
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError(
                "upstream sent invalid JSON", kind="upstream_bad_response", retryable=True
            ) from exc
        usage = _usage_from(data.get("usage")) or Usage(estimated=True)
        return data, usage

    async def open_stream(
        self, body: dict[str, Any], model: str, client_wants_usage: bool, capture: bool = False
    ) -> _OpenAIStream:
        timeouts = self.config.timeouts
        request = self._client.build_request(
            "POST",
            "/chat/completions",
            json=self._request_body(body, model, stream=True),
            headers=self._headers,
            timeout=httpx.Timeout(timeouts.first_token, connect=timeouts.connect),
        )
        return await open_sse(
            self._client,
            request,
            timeouts.connect + timeouts.first_token,
            lambda response: _OpenAIStream(
                response, client_wants_usage, time.monotonic() + timeouts.total, capture
            ),
        )

    async def aclose(self) -> None:
        await self._client.aclose()
