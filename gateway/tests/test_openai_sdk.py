"""The official OpenAI Python SDK, pointed at the gateway, works unchanged."""

from __future__ import annotations

import openai
import pytest
from openai import AsyncOpenAI

from .conftest import Env


async def test_openai_sdk_round_trip(env: Env) -> None:
    key = await env.new_key()
    client = AsyncOpenAI(base_url="http://gateway/v1", api_key=key, http_client=env.client)

    reply = await client.chat.completions.create(
        model="default", messages=[{"role": "user", "content": "hello there"}]
    )
    assert reply.choices[0].message.content
    assert reply.usage is not None and reply.usage.completion_tokens == 16

    stream = await client.chat.completions.create(
        model="default",
        messages=[{"role": "user", "content": "hello there"}],
        stream=True,
        stream_options={"include_usage": True},
    )
    text, usage = "", None
    async for chunk in stream:
        if chunk.choices:
            text += chunk.choices[0].delta.content or ""
        if chunk.usage:
            usage = chunk.usage
    assert len(text.split()) == 16
    assert usage is not None and usage.completion_tokens == 16

    models = [m.id async for m in client.models.list()]
    assert "default" in models


async def test_openai_sdk_sees_gateway_errors_as_its_own(env: Env) -> None:
    key = await env.new_key(rpm=1)
    client = AsyncOpenAI(
        base_url="http://gateway/v1", api_key=key, http_client=env.client, max_retries=0
    )
    with pytest.raises(openai.NotFoundError):
        await client.chat.completions.create(
            model="no-such-route", messages=[{"role": "user", "content": "x"}]
        )
    await client.chat.completions.create(
        model="default", messages=[{"role": "user", "content": "x"}]
    )
    with pytest.raises(openai.RateLimitError):
        await client.chat.completions.create(
            model="default", messages=[{"role": "user", "content": "x"}]
        )
    stranger = AsyncOpenAI(
        base_url="http://gateway/v1",
        api_key="sk-sy-000000000000.nope",
        http_client=env.client,
        max_retries=0,
    )
    with pytest.raises(openai.AuthenticationError):
        await stranger.chat.completions.create(
            model="default", messages=[{"role": "user", "content": "x"}]
        )
