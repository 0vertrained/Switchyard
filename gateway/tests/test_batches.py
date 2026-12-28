"""Batches: sent to Anthropic's batch API, read back, counted once at batch prices, deleted.

A fake Anthropic batch API stands behind the real adapter, so these tests cover the
translation both ways as well as the gateway's checks and its accounting.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from switchyard_gateway.config import ProviderConfig
from switchyard_gateway.providers import ProviderError, build_provider
from switchyard_gateway.providers.anthropic import BATCH_PRICE_FACTOR

from .conftest import Env, config_with, running_env

# Prices for claude/claude-model, per million tokens.
INPUT_PRICE, OUTPUT_PRICE = 3.0, 15.0
# Every fake answer uses this many tokens.
USED_IN, USED_OUT = 20, 100
COST_EACH = round((USED_IN * INPUT_PRICE + USED_OUT * OUTPUT_PRICE) / 1e6 * BATCH_PRICE_FACTOR, 8)


class FakeBatchAPI:
    """Anthropic's Message Batches API, as far as the gateway uses it."""

    def __init__(self) -> None:
        self.batches: dict[str, list[dict[str, Any]]] = {}
        self.ended: set[str] = set()
        self.calls: list[tuple[str, str]] = []
        self.fail_positions: set[int] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        assert request.headers["x-api-key"] == "batch-secret"
        if request.method == "POST" and path == "/v1/messages/batches":
            batch_id = f"msgbatch_{len(self.batches) + 1}"
            self.batches[batch_id] = json.loads(request.content)["requests"]
            return httpx.Response(200, json={"id": batch_id, "processing_status": "in_progress"})
        parts = path.split("/")  # "", v1, messages, batches, id[, results|cancel]
        batch_id = parts[4]
        if batch_id not in self.batches:
            return httpx.Response(404, json={"error": {"message": "not found"}})
        if request.method == "DELETE":
            return httpx.Response(200, json={"id": batch_id, "type": "message_batch_deleted"})
        if path.endswith("/cancel"):
            return httpx.Response(200, json={"id": batch_id, "processing_status": "canceling"})
        if path.endswith("/results"):
            lines = []
            for position, sent in enumerate(self.batches[batch_id]):
                if position in self.fail_positions:
                    result = {
                        "type": "errored",
                        "error": {"type": "error", "error": {"message": "overloaded"}},
                    }
                else:
                    result = {
                        "type": "succeeded",
                        "message": {
                            "model": sent["params"]["model"],
                            "content": [{"type": "text", "text": f"answer {position}"}],
                            "stop_reason": "end_turn",
                            "usage": {"input_tokens": USED_IN, "output_tokens": USED_OUT},
                        },
                    }
                lines.append(json.dumps({"custom_id": sent["custom_id"], "result": result}))
            return httpx.Response(200, text="\n".join(reversed(lines)))  # any order, as promised
        ended = batch_id in self.ended
        count = len(self.batches[batch_id])
        return httpx.Response(
            200,
            json={
                "id": batch_id,
                "processing_status": "ended" if ended else "in_progress",
                "request_counts": {
                    "processing": 0 if ended else count,
                    "succeeded": count if ended else 0,
                },
            },
        )


def batch_config() -> dict[str, Any]:
    config = config_with()
    config["providers"]["claude"] = {
        "kind": "anthropic",
        "base_url": "https://anthropic.test",
        "api_key_env": "TEST_BATCH_KEY",
    }
    config["pricing"]["claude/claude-model"] = {
        "input_per_mtok": INPUT_PRICE,
        "output_per_mtok": OUTPUT_PRICE,
    }
    config["routes"]["judge"] = {"targets": [{"provider": "claude", "model": "claude-model"}]}
    return config


@pytest.fixture
async def batch_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Env, FakeBatchAPI]]:
    monkeypatch.setenv("TEST_BATCH_KEY", "batch-secret")
    api = FakeBatchAPI()
    async with running_env(tmp_path, config=batch_config()) as env:
        env.gateway.providers["claude"] = build_provider(
            "claude", env.gateway.config.providers["claude"], httpx.MockTransport(api.handler)
        )
        yield env, api


def requests(n: int, max_tokens: int = 200) -> list[dict[str, Any]]:
    return [
        {
            "custom_id": f"item-{i}",
            "body": {
                "messages": [
                    {"role": "system", "content": "Grade the answer."},
                    {"role": "user", "content": f"question {i}"},
                ],
                "max_tokens": max_tokens,
            },
        }
        for i in range(n)
    ]


async def submit(env: Env, key: str, **body: Any) -> httpx.Response:
    payload = {"model": "claude/claude-model", "requests": requests(3), **body}
    return await env.client.post(
        "/v1/batches",
        json=payload,
        headers={
            "Authorization": f"Bearer {key}",
            "X-Switchyard-Task": "eval.judge",
            "X-Switchyard-Session": "eval:run-1",
        },
    )


async def get(env: Env, key: str, batch_id: str) -> httpx.Response:
    return await env.client.get(
        f"/v1/batches/{batch_id}", headers={"Authorization": f"Bearer {key}"}
    )


async def delete(env: Env, key: str, batch_id: str) -> httpx.Response:
    return await env.client.delete(
        f"/v1/batches/{batch_id}", headers={"Authorization": f"Bearer {key}"}
    )


async def test_a_batch_is_sent_read_counted_once_and_deleted(batch_env) -> None:
    env, api = batch_env
    key = await env.new_key()
    sent = await submit(env, key)
    assert sent.status_code == 200, sent.text
    batch = sent.json()
    assert batch["requests"] == 3 and batch["status"] == "submitted"
    assert (batch["model"], batch["route"]) == ("claude/claude-model", "direct")
    assert batch["estimate_usd"] > 3 * COST_EACH, "the worst case is reserved, not the likely cost"

    (provider_batch,) = api.batches.values()
    assert [r["custom_id"] for r in provider_batch] == ["r0", "r1", "r2"], (
        "the provider sees positions, never the caller's own ids"
    )
    params = provider_batch[0]["params"]
    assert params["model"] == "claude-model" and params["max_tokens"] == 200
    assert params["system"] == "Grade the answer." and "stream" not in params

    waiting = await get(env, key, batch["id"])
    assert waiting.json()["status"] == "in_progress"
    await env.flush()
    assert not env.store.requests, "nothing is counted before the batch ends"
    key_id = next(iter(env.store.keys))
    assert env.gateway.budgets.committed(key_id) == pytest.approx(batch["estimate_usd"])

    api.ended.add("msgbatch_1")
    done = (await get(env, key, batch["id"])).json()
    assert done["status"] == "ended"
    by_id = {r["custom_id"]: r for r in done["results"]}
    assert set(by_id) == {"item-0", "item-1", "item-2"}
    assert by_id["item-2"]["response"]["choices"][0]["message"]["content"] == "answer 2"
    assert by_id["item-0"]["cost_usd"] == pytest.approx(COST_EACH)
    assert done["cost_usd"] == pytest.approx(3 * COST_EACH)

    def content(results: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
        return sorted(
            (r["custom_id"], r["ok"], r["cost_usd"], r["response"]["choices"]) for r in results
        )

    again = (await get(env, key, batch["id"])).json()
    assert content(again["results"]) == content(done["results"]), "results can be read again"
    await env.flush()
    records = list(env.store.requests.values())
    assert len(records) == 3, "each result is counted once, however often it is read"
    assert {r.batch_id for r in records} == {batch["id"]}
    assert {(r.task, r.session) for r in records} == {("eval.judge", "eval:run-1")}
    assert {r.route for r in records} == {"direct"}, "named as a direct chat request is"
    assert sum(r.cost_usd for r in records) == pytest.approx(3 * COST_EACH)
    assert env.gateway.budgets.committed(key_id) == pytest.approx(3 * COST_EACH), (
        "the reservation gives way to the real cost"
    )

    deleted = await delete(env, key, batch["id"])
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    assert ("DELETE", "/v1/messages/batches/msgbatch_1") in api.calls
    assert (await get(env, key, batch["id"])).json()["status"] == "deleted"


async def test_a_failed_request_is_reported_and_not_billed(batch_env) -> None:
    env, api = batch_env
    key = await env.new_key()
    api.fail_positions = {1}
    batch = (await submit(env, key)).json()
    api.ended.add("msgbatch_1")
    done = (await get(env, key, batch["id"])).json()
    failed = next(r for r in done["results"] if r["custom_id"] == "item-1")
    assert failed["ok"] is False and failed["response"] is None
    assert failed["error"] == {"message": "overloaded", "type": "batch_errored"}
    assert failed["cost_usd"] == 0.0
    assert done["cost_usd"] == pytest.approx(2 * COST_EACH)
    await env.flush()
    outcomes = sorted(r.outcome for r in env.store.requests.values())
    assert outcomes == ["error", "ok", "ok"]


async def test_a_batch_that_could_overspend_is_refused_before_it_is_sent(batch_env) -> None:
    env, api = batch_env
    # Each request's worst case is about $0.0015 here, so three fit in $0.008 but six do not.
    key = await env.new_key(daily_budget_usd=0.008)
    first = await submit(env, key)
    assert first.status_code == 200, first.text
    second = await submit(env, key)
    assert second.status_code == 429, "the first batch's worst case is still reserved"
    assert second.json()["error"]["code"] == "budget_exceeded"
    assert "left in this key's daily budget" in second.json()["error"]["message"]
    capped = await submit(env, await env.new_key(), max_cost_usd=0.001)
    assert capped.status_code == 400 and capped.json()["error"]["code"] == "over_max_cost"
    assert len(api.batches) == 1, "refused batches never reach the provider"


async def test_two_batches_sent_together_cannot_both_use_the_same_budget(batch_env) -> None:
    env, api = batch_env
    key = await env.new_key(daily_budget_usd=0.008)  # room for one of these, as above
    [record] = [k for k in await env.store.list_keys() if k.daily_budget_usd == 0.008]
    provider = env.gateway.providers["claude"]
    send, arrived, go = provider.submit_batch, asyncio.Event(), asyncio.Event()

    async def slowly(model: str, bodies: list[dict[str, Any]]) -> str:
        arrived.set()
        await go.wait()
        return await send(model, bodies)

    provider.submit_batch = slowly
    first = asyncio.create_task(submit(env, key))
    await arrived.wait()
    # The database knows nothing of the first yet, and a refresh must not forget it either.
    env.gateway.budgets.set_reserved(await env.store.open_batch_estimates())
    asyncio.get_running_loop().call_later(5, go.set)  # so a second one let through ends the test
    second = await submit(env, key)
    go.set()
    sent = await first
    assert sent.status_code == 200, sent.text
    assert second.status_code == 429 and second.json()["error"]["code"] == "budget_exceeded"
    assert len(api.batches) == 1
    # Counted once afterwards, not once held and once reserved.
    committed = env.gateway.budgets.committed(record.key_id)
    assert committed == pytest.approx(sent.json()["estimate_usd"])

    # One that fails gives its share back.
    async def refuses(model: str, bodies: list[dict[str, Any]]) -> str:
        raise ProviderError("try later", kind="overloaded")

    provider.submit_batch = refuses
    other = await env.new_key(daily_budget_usd=0.008)
    assert (await submit(env, other)).status_code >= 500
    provider.submit_batch = send
    assert (await submit(env, other)).status_code == 200


async def test_a_batch_needs_one_model_with_a_batch_api(batch_env) -> None:
    env, _ = batch_env
    key = await env.new_key()
    no_api = await submit(env, key, model="fake-a/fake-small")
    assert no_api.status_code == 400 and no_api.json()["error"]["code"] == "batch_not_supported"
    two_targets = await submit(env, key, model="default")
    assert two_targets.status_code == 400 and "cannot fall back" in two_targets.text
    one_target = await submit(env, key, model="judge")
    assert one_target.status_code == 200, "a route with one batch-capable target is fine"
    not_allowed = await submit(env, await env.new_key(allowed_models=["fake-a/fake-small"]))
    assert not_allowed.status_code == 403
    unknown = await submit(env, key, model="claude/unknown")
    assert unknown.status_code in (403, 404)


async def test_requests_in_a_batch_are_checked(batch_env) -> None:
    env, api = batch_env
    key = await env.new_key()
    streaming = requests(2)
    streaming[1]["body"]["stream"] = True
    assert (await submit(env, key, requests=streaming)).status_code == 400
    twins = requests(2)
    twins[1]["custom_id"] = twins[0]["custom_id"]
    assert "own custom_id" in (await submit(env, key, requests=twins)).text
    bad_id = requests(1)
    bad_id[0]["custom_id"] = "../../etc"
    assert (await submit(env, key, requests=bad_id)).status_code == 400
    tools = requests(1)
    tools[0]["body"]["tools"] = [{"type": "function", "function": {"name": "f"}}]
    refused = await submit(env, key, requests=tools)
    assert refused.status_code == 400 and refused.json()["error"]["code"] == "unsupported_request"
    assert not api.batches


async def test_a_retried_submission_returns_the_batch_already_sent(batch_env) -> None:
    env, api = batch_env
    key = await env.new_key()
    first = (await submit(env, key, idempotency_key="run-1-judge-0")).json()
    second = (await submit(env, key, idempotency_key="run-1-judge-0")).json()
    assert first["id"] == second["id"]
    assert len(api.batches) == 1, "the retry was not paid for twice"
    other = (await submit(env, key, idempotency_key="run-1-judge-1")).json()
    assert other["id"] != first["id"]


async def test_another_keys_batch_cannot_be_read_or_deleted(batch_env) -> None:
    env, api = batch_env
    owner, stranger = await env.new_key(), await env.new_key()
    batch = (await submit(env, owner)).json()
    api.ended.add("msgbatch_1")
    assert (await get(env, stranger, batch["id"])).status_code == 404
    assert (await delete(env, stranger, batch["id"])).status_code == 404
    assert (await get(env, owner, "batch_nonexistent")).status_code == 404


async def test_a_batch_is_deleted_only_once_its_cost_is_counted(batch_env) -> None:
    env, api = batch_env
    key = await env.new_key()
    batch = (await submit(env, key)).json()
    early = await delete(env, key, batch["id"])
    assert early.status_code == 409 and early.json()["error"]["code"] == "batch_not_counted"
    assert not any(method == "DELETE" for method, _ in api.calls)


async def test_the_sweep_counts_a_batch_nobody_comes_back_for(batch_env) -> None:
    env, api = batch_env
    key = await env.new_key()
    batch = (await submit(env, key)).json()
    assert await env.gateway.batches.sweep() == 0, "still running"
    api.ended.add("msgbatch_1")
    assert await env.gateway.batches.sweep() == 1
    assert await env.gateway.batches.sweep() == 0, "counted batches are not looked at again"
    await env.flush()
    assert len(env.store.requests) == 3
    late = (await get(env, key, batch["id"])).json()
    assert len(late["results"]) == 3, "the caller can still read the results"
    await env.flush()
    assert len(env.store.requests) == 3, "and reading them does not count them again"


async def test_a_batch_the_gateway_cannot_record_is_cancelled(batch_env, monkeypatch) -> None:
    env, api = batch_env
    key = await env.new_key()

    async def broken(record: Any) -> None:
        raise ValueError("no room")

    monkeypatch.setattr(env.store, "create_batch", broken)
    refused = await submit(env, key)
    assert refused.status_code == 503
    assert ("POST", "/v1/messages/batches/msgbatch_1/cancel") in api.calls


async def test_a_batch_id_cannot_reach_another_endpoint() -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json={})

    config = ProviderConfig(kind="anthropic", base_url="https://anthropic.test")
    provider = build_provider("claude", config, httpx.MockTransport(handler))
    for bad in ("../../v1/messages", "msgbatch_1/results?x", ""):
        with pytest.raises(ProviderError):
            await provider.batch_status(bad)  # type: ignore[attr-defined]
    assert not sent
    await provider.aclose()


async def test_the_eval_engines_client_reads_what_the_gateway_sends(batch_env) -> None:
    client_module = pytest.importorskip("switchyard_evals.client")
    env, api = batch_env
    key = await env.new_key()
    client = client_module.Gateway(
        "http://gateway/v1", key, max_tokens=300, transport=httpx.ASGITransport(app=env.app)
    )
    try:
        messages = [{"role": "user", "content": "grade this"}]
        sent = await client.submit_batch(
            "claude/claude-model",
            [("j0", messages), ("j1", messages)],
            task="eval.judge",
            session="eval:run-1",
            idempotency_key="judge-abc",
            max_cost_usd=1.0,
        )
        assert sent.status == "submitted" and sent.estimate_usd > 0
        assert api.batches["msgbatch_1"][0]["params"]["max_tokens"] == 300
        assert (await client.batch(sent.batch_id)).status == "in_progress"
        api.ended.add("msgbatch_1")
        done = await client.batch(sent.batch_id)
        assert done.status == "ended"
        replies = {r.custom_id: r for r in done.replies}
        assert replies["j1"].ok and replies["j1"].text == "answer 1"
        assert replies["j1"].cost_usd == pytest.approx(COST_EACH)
        assert (replies["j1"].input_tokens, replies["j1"].output_tokens) == (USED_IN, USED_OUT)
        await client.delete_batch(sent.batch_id)
        assert (await client.batch(sent.batch_id)).status == "deleted"
        with pytest.raises(client_module.ModelError) as refused:
            await client.submit_batch(
                "claude/claude-model",
                [("j0", messages)],
                task="eval.judge",
                session="eval:run-1",
                idempotency_key="judge-def",
                max_cost_usd=0.000001,
            )
        assert not refused.value.retryable, "asking again will not make it cheaper"
    finally:
        await client.aclose()
