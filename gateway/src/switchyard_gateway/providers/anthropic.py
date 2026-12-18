"""Anthropic's Messages API, translated to and from the OpenAI chat format.

Covers text conversations: system prompts, user and assistant turns, sampling settings,
stop sequences and streaming. Requests with tools or images are refused with a
fallback-able error, so a route can send them to a provider that handles them.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..config import ProviderConfig
from ..records import Usage
from .base import ProviderError, error_from_exception, error_from_response, open_sse

API_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 1024

_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}


def _unsupported(what: str) -> ProviderError:
    return ProviderError(
        f"the anthropic adapter does not support {what} yet",
        kind="unsupported_request",
        counts_against_provider=False,
    )


def _text_of(content: Any) -> list[dict[str, str]] | str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        blocks: list[dict[str, str]] = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "text":
                raise _unsupported("non-text message parts")
            blocks.append({"type": "text", "text": str(part.get("text", ""))})
        return blocks
    if content is None:
        return ""
    raise _unsupported("this message content")


def to_anthropic(
    body: dict[str, Any], model: str, stream: bool, max_tokens: int = DEFAULT_MAX_TOKENS
) -> dict[str, Any]:
    if body.get("tools") or body.get("functions"):
        raise _unsupported("tools")
    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []
    for message in body.get("messages", []):
        role = message.get("role")
        if role in ("system", "developer"):
            text = _text_of(message.get("content"))
            system_parts.append(
                text if isinstance(text, str) else "\n".join(b["text"] for b in text)
            )
        elif role in ("user", "assistant"):
            messages.append({"role": role, "content": _text_of(message.get("content"))})
        else:
            raise _unsupported(f"{role!r} messages")
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": int(
            body.get("max_completion_tokens") or body.get("max_tokens") or max_tokens
        ),
        "stream": stream,
    }
    if system_parts:
        payload["system"] = "\n\n".join(system_parts)
    if body.get("temperature") is not None:
        payload["temperature"] = min(float(body["temperature"]), 1.0)
    if body.get("top_p") is not None:
        payload["top_p"] = float(body["top_p"])
    stop = body.get("stop")
    if stop:
        payload["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
    return payload


def from_anthropic(data: dict[str, Any], model: str) -> tuple[dict[str, Any], Usage]:
    text = "".join(
        block.get("text", "") for block in data.get("content", []) if block.get("type") == "text"
    )
    usage_in = data.get("usage") or {}
    usage = Usage(
        input_tokens=int(usage_in.get("input_tokens") or 0),
        output_tokens=int(usage_in.get("output_tokens") or 0),
    )
    body = {
        "id": f"chatcmpl-{data.get('id', uuid.uuid4().hex)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": _FINISH.get(data.get("stop_reason") or "", "stop"),
            }
        ],
        "usage": {
            "prompt_tokens": usage.input_tokens,
            "completion_tokens": usage.output_tokens,
            "total_tokens": usage.input_tokens + usage.output_tokens,
        },
    }
    return body, usage


class _AnthropicStream:
    def __init__(
        self,
        response: httpx.Response,
        model: str,
        client_wants_usage: bool,
        deadline: float,
        capture: bool = False,
    ):
        self._capture = capture
        self.captured: list[str] = []
        self._response = response
        self._lines = response.aiter_lines()
        self._model = model
        self._client_wants_usage = client_wants_usage
        self._deadline = deadline
        self._id = f"chatcmpl-{uuid.uuid4().hex}"
        self._created = int(time.time())
        self._input_tokens = 0
        self._output_tokens = 0
        self._finish: str | None = None
        self._done = False
        self.first_chunks: list[bytes] = []
        self.usage: Usage | None = None
        self.output_chars = 0

    def _chunk(
        self, delta: dict[str, Any], finish: str | None = None, usage: dict[str, int] | None = None
    ) -> bytes:
        payload: dict[str, Any] = {
            "id": self._id,
            "object": "chat.completion.chunk",
            "created": self._created,
            "model": self._model,
            "choices": []
            if usage is not None
            else [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        if usage is not None:
            payload["usage"] = usage
        return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()

    def _frames(self, line: str) -> list[bytes]:
        if not line.startswith("data:"):
            return []
        try:
            event = json.loads(line[5:].strip())
        except json.JSONDecodeError:
            return []
        kind = event.get("type")
        if kind == "message_start":
            usage = (event.get("message") or {}).get("usage") or {}
            self._input_tokens = int(usage.get("input_tokens") or 0)
            return [self._chunk({"role": "assistant", "content": ""})]
        if kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                text = delta.get("text", "")
                self.output_chars += len(text)
                if self._capture:
                    self.captured.append(text)
                return [self._chunk({"content": text})]
            return []
        if kind == "message_delta":
            self._finish = _FINISH.get((event.get("delta") or {}).get("stop_reason") or "", "stop")
            usage = event.get("usage") or {}
            self._output_tokens = int(usage.get("output_tokens") or self._output_tokens)
            return []
        if kind == "message_stop":
            self._done = True
            self.usage = Usage(self._input_tokens, self._output_tokens)
            frames = [self._chunk({}, finish=self._finish or "stop")]
            if self._client_wants_usage:
                frames.append(
                    self._chunk(
                        {},
                        usage={
                            "prompt_tokens": self._input_tokens,
                            "completion_tokens": self._output_tokens,
                            "total_tokens": self._input_tokens + self._output_tokens,
                        },
                    )
                )
            frames.append(b"data: [DONE]\n\n")
            return frames
        if kind == "error":
            error = event.get("error") or {}
            raise ProviderError(
                f"upstream stream error: {str(error.get('message', error))[:300]}",
                kind="upstream_stream_error",
                retryable=error.get("type") == "overloaded_error",
            )
        return []

    async def prime(self) -> None:
        """Read until the first event arrives, before anything reaches the client."""
        async for line in self._lines:
            frames = self._frames(line)
            if frames:
                self.first_chunks.extend(frames)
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
                for frame in self._frames(line):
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


class AnthropicProvider:
    def __init__(self, name: str, config: ProviderConfig, client: httpx.AsyncClient):
        self.name = name
        self.config = config
        self._client = client
        self._headers = {"anthropic-version": API_VERSION}
        self._max_tokens = config.max_output_tokens or DEFAULT_MAX_TOKENS
        api_key = config.api_key()
        if api_key:
            self._headers["x-api-key"] = api_key

    async def complete(self, body: dict[str, Any], model: str) -> tuple[dict[str, Any], Usage]:
        payload = to_anthropic(body, model, stream=False, max_tokens=self._max_tokens)
        try:
            async with asyncio.timeout(self.config.timeouts.total):
                response = await self._client.post(
                    "/v1/messages", json=payload, headers=self._headers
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
        return from_anthropic(data, model)

    async def open_stream(
        self, body: dict[str, Any], model: str, client_wants_usage: bool, capture: bool = False
    ) -> _AnthropicStream:
        timeouts = self.config.timeouts
        payload = to_anthropic(body, model, stream=True, max_tokens=self._max_tokens)
        request = self._client.build_request(
            "POST",
            "/v1/messages",
            json=payload,
            headers=self._headers,
            timeout=httpx.Timeout(timeouts.first_token, connect=timeouts.connect),
        )
        return await open_sse(
            self._client,
            request,
            timeouts.connect + timeouts.first_token,
            lambda response: _AnthropicStream(
                response, model, client_wants_usage, time.monotonic() + timeouts.total, capture
            ),
        )

    async def aclose(self) -> None:
        await self._client.aclose()
