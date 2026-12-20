"""The eval engine's client for the gateway: what it sends."""

from __future__ import annotations

import json

import httpx
from switchyard_evals.client import Gateway


async def test_answers_and_judgments_ask_for_their_own_lengths() -> None:
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        reply = {"choices": [{"message": {"content": "ok"}}], "usage": {}}
        return httpx.Response(200, json=reply, headers={"X-Switchyard-Cost-Usd": "0.001"})

    client = Gateway("http://gateway/v1", "key", transport=httpx.MockTransport(handler))
    messages = [{"role": "user", "content": "hi"}]
    await client.complete("m", messages, task="t", session="s", max_tokens=32_000)
    await client.complete("judge", messages, task="eval.judge", session="s")
    assert [body["max_tokens"] for body in sent] == [32_000, 4096]
