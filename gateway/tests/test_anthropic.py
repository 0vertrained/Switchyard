"""The Anthropic adapter: request and response translation, streaming, and errors."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from switchyard_gateway.config import ProviderConfig
from switchyard_gateway.providers import ProviderError, build_provider
from switchyard_gateway.providers.anthropic import from_anthropic, to_anthropic

from .conftest import config_with, running_env, sse_events

CONFIG = ProviderConfig(
    kind="anthropic", base_url="https://anthropic.test", api_key_env="TEST_ANTHROPIC_KEY"
)

MESSAGE = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "content": [{"type": "text", "text": "Hello from the fake Anthropic."}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 12, "output_tokens": 7},
}


def sse(*events: dict[str, Any]) -> bytes:
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


STREAM = sse(
    {"type": "message_start", "message": {"id": "msg_2", "usage": {"input_tokens": 9}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "ping"},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi"}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": " there"}},
    {"type": "content_block_stop", "index": 0},
    {
        "type": "message_delta",
        "delta": {"stop_reason": "max_tokens"},
        "usage": {"output_tokens": 4},
    },
    {"type": "message_stop"},
)


def test_request_translation() -> None:
    body = {
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "developer", "content": [{"type": "text", "text": "Use metric units."}]},
            {"role": "user", "content": "How far is the moon?"},
        ],
        "temperature": 1.5,
        "stop": "END",
        "max_tokens": 300,
    }
    payload = to_anthropic(body, "claude-model", stream=False)
    assert payload["system"] == "Be brief.\n\nUse metric units."
    assert payload["messages"] == [{"role": "user", "content": "How far is the moon?"}]
    assert payload["max_tokens"] == 300
    assert payload["temperature"] == 1.0, "Anthropic's range is 0 to 1"
    assert payload["stop_sequences"] == ["END"]
    defaults = to_anthropic({"messages": [{"role": "user", "content": "x"}]}, "m", stream=True)
    assert defaults["max_tokens"] == 1024 and defaults["stream"] is True


@pytest.mark.parametrize(
    "body",
    [
        {"messages": [{"role": "user", "content": "x"}], "tools": [{"type": "function"}]},
        {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {}}]}]},
        {"messages": [{"role": "tool", "content": "x"}]},
    ],
)
def test_unsupported_requests_can_fall_back(body: dict[str, Any]) -> None:
    with pytest.raises(ProviderError) as caught:
        to_anthropic(body, "m", stream=False)
    assert caught.value.kind == "unsupported_request"
    assert caught.value.fallback and not caught.value.counts_against_provider


def test_response_translation() -> None:
    body, usage = from_anthropic(MESSAGE, "claude-model")
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "Hello from the fake Anthropic."
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"] == {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19}
    assert (usage.input_tokens, usage.output_tokens) == (12, 7)


async def test_complete_sends_the_right_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_ANTHROPIC_KEY", "secret-key")
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=MESSAGE)

    provider = build_provider("anthropic", CONFIG, httpx.MockTransport(handler))
    _, usage = await provider.complete(
        {"messages": [{"role": "user", "content": "hi"}]}, "claude-model"
    )
    assert seen["url"] == "https://anthropic.test/v1/messages"
    assert seen["headers"]["x-api-key"] == "secret-key"
    assert seen["headers"]["anthropic-version"] == "2023-06-01"
    assert seen["body"]["model"] == "claude-model"
    assert usage.output_tokens == 7
    await provider.aclose()


async def test_a_provider_sets_the_answer_length_when_a_request_names_none() -> None:
    # OpenAI-style clients such as Ensemble send no max_tokens and expect the model's own limit.
    # Anthropic's API needs one, and 1,024 tokens would cut an agent's answer short.
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["max_tokens"])
        return httpx.Response(200, json=MESSAGE)

    config = CONFIG.model_copy(update={"max_output_tokens": 32_000})
    provider = build_provider("anthropic", config, httpx.MockTransport(handler))
    await provider.complete({"messages": [{"role": "user", "content": "hi"}]}, "m")
    await provider.complete(
        {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 50}, "m"
    )
    assert seen == [32_000, 50], "the request's own limit still wins"
    await provider.aclose()


async def test_streaming_translation() -> None:
    provider = build_provider(
        "anthropic",
        CONFIG,
        httpx.MockTransport(lambda request: httpx.Response(200, content=STREAM)),
    )
    stream = await provider.open_stream(
        {"messages": [{"role": "user", "content": "hi"}]}, "claude-model", client_wants_usage=True
    )
    frames = list(stream.first_chunks) + [frame async for frame in stream.rest()]
    events = [
        "[DONE]" if frame == b"data: [DONE]\n\n" else json.loads(frame.decode()[6:])
        for frame in frames
    ]
    assert events[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    text = "".join(e["choices"][0]["delta"].get("content", "") for e in events[1:3])
    assert text == "Hi there"
    assert events[3]["choices"][0]["finish_reason"] == "length"
    assert events[4]["usage"] == {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}
    assert events[-1] == "[DONE]"
    assert stream.usage is not None and stream.usage.output_tokens == 4
    await stream.aclose()
    await provider.aclose()


async def test_overloaded_is_retryable() -> None:
    provider = build_provider(
        "anthropic",
        CONFIG,
        httpx.MockTransport(
            lambda request: httpx.Response(529, json={"error": {"type": "overloaded_error"}})
        ),
    )
    with pytest.raises(ProviderError) as caught:
        await provider.complete({"messages": [{"role": "user", "content": "hi"}]}, "m")
    assert caught.value.retryable and caught.value.status == 529
    await provider.aclose()


async def test_gateway_falls_back_from_anthropic_for_tool_calls(tmp_path: Path) -> None:
    """A request Anthropic's adapter cannot carry moves to the next target untouched."""
    config = config_with()
    config["providers"]["claude"] = {"kind": "anthropic", "base_url": "https://anthropic.test"}
    config["pricing"]["claude/claude-model"] = {"input_per_mtok": 3.0, "output_per_mtok": 15.0}
    config["routes"]["mixed"] = {
        "targets": [
            {"provider": "claude", "model": "claude-model"},
            {"provider": "fake-b", "model": "fake-small"},
        ]
    }
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if json.loads(request.content).get("stream"):
            return httpx.Response(200, content=STREAM)
        return httpx.Response(200, json=MESSAGE)

    async with running_env(tmp_path, config=config) as env:
        env.gateway.providers["claude"] = build_provider(
            "claude", env.gateway.config.providers["claude"], httpx.MockTransport(handler)
        )
        key = await env.new_key()
        plain = await env.chat(key, model="mixed")
        assert plain.headers["x-switchyard-provider"] == "claude"
        assert plain.json()["choices"][0]["message"]["content"].startswith("Hello")
        streamed = await env.chat(key, model="mixed", stream=True)
        assert sse_events(streamed)[-1] == "[DONE]"
        with_tools = await env.chat(
            key, model="mixed", tools=[{"type": "function", "function": {"name": "f"}}]
        )
        assert with_tools.status_code == 200
        assert with_tools.headers["x-switchyard-provider"] == "fake-b"
        assert len(calls) == 2, "the tool request never reached Anthropic"
