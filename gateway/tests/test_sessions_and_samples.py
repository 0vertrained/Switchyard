"""Phase 2 additions: sessions, per-task views and metrics, key changes, and content samples."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
from switchyard_gateway.records import utcnow
from switchyard_gateway.service import sample_draw, session_tag

from .conftest import ADMIN, Env, config_with, running_env, sse_events


def key_id_of(key: str) -> str:
    return key.removeprefix("sk-sy-").split(".")[0]


# ---- sessions and tasks ----------------------------------------------------------------


def test_session_tag() -> None:
    assert session_tag(None) == ""
    assert session_tag("run:20261218173012-a1B2c3") == "run:20261218173012-a1B2c3"
    assert session_tag(" chat/one two ") == "chat-one-two"
    assert len(session_tag("x" * 500)) == 64


async def test_requests_carry_their_session_and_task(env: Env) -> None:
    key = await env.new_key()
    headers = {
        "X-Switchyard-Session": "run:42",
        "X-Switchyard-Task": "ensemble.developer.change_set",
    }
    for _ in range(3):
        assert (await env.chat(key, headers=headers)).status_code == 200
    streamed = await env.chat(
        key,
        stream=True,
        headers={"X-Switchyard-Session": "run:42", "X-Switchyard-Task": "ensemble.reviewer.review"},
    )
    assert sse_events(streamed)[-1] == "[DONE]"
    await env.chat(key, headers={"X-Switchyard-Session": "run:43"})
    await env.flush()

    detail = (await env.client.get("/admin/ledger/sessions/run:42", headers=ADMIN)).json()
    assert detail["totals"]["requests"] == 4
    assert detail["totals"]["output_tokens"] == 4 * 16
    assert [t["task"] for t in detail["by_task"]] == [
        "ensemble.developer.change_set",
        "ensemble.reviewer.review",
    ]
    assert detail["by_task"][0]["requests"] == 3
    assert detail["totals"]["cost_usd"] == pytest.approx(4 * 0.000034)

    sessions = (await env.client.get("/admin/ledger/sessions", headers=ADMIN)).json()["data"]
    assert {s["session"] for s in sessions} == {"run:42", "run:43"}
    tasks = (await env.client.get("/admin/ledger/tasks", headers=ADMIN)).json()["data"]
    assert {t["task"]: t["requests"] for t in tasks} == {
        "ensemble.developer.change_set": 3,
        "ensemble.reviewer.review": 1,
        "untagged": 1,
    }
    assert tasks[0]["p50_latency_ms"] is not None

    missing = await env.client.get("/admin/ledger/sessions/run:nope", headers=ADMIN)
    assert missing.status_code == 404


async def test_task_metrics_cap_their_labels(tmp_path: Path) -> None:
    async with running_env(tmp_path, task_label_limit=2) as env:
        key = await env.new_key()
        for task in ("one", "two", "three", "four"):
            await env.chat(key, headers={"X-Switchyard-Task": task})
        text = (await env.client.get("/metrics")).text
        assert 'switchyard_task_requests_total{outcome="ok",task="one"} 1.0' in text
        assert 'switchyard_task_requests_total{outcome="ok",task="two"} 1.0' in text
        assert 'switchyard_task_requests_total{outcome="ok",task="other"} 2.0' in text
        assert 'task="three"' not in text


async def test_models_list_includes_priced_direct_models(tmp_path: Path) -> None:
    config = config_with()
    config["pricing"]["fake-b/fake-large"] = {"input_per_mtok": 2, "output_per_mtok": 4}
    config["pricing"]["gone/old-model"] = {"input_per_mtok": 2, "output_per_mtok": 4}
    async with running_env(tmp_path, config=config) as env:
        key = await env.new_key()
        listed = await env.client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
        names = [m["id"] for m in listed.json()["data"]]
        assert "fake-b/fake-large" in names
        assert "gone/old-model" not in names, "its provider is not configured"
        assert (await env.chat(key, model="fake-b/fake-large")).status_code == 200


# ---- changing a key --------------------------------------------------------------------


async def test_key_limits_can_change(env: Env) -> None:
    key = await env.new_key(rpm=1, daily_budget_usd=0.000001)
    key_id = key_id_of(key)
    assert (await env.chat(key)).status_code == 200
    assert (await env.chat(key)).status_code == 429

    changed = await env.client.patch(
        f"/admin/keys/{key_id}", json={"rpm": 100, "daily_budget_usd": None}, headers=ADMIN
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["key"]["rpm"] == 100
    assert changed.json()["key"]["daily_budget_usd"] is None
    assert (await env.chat(key)).status_code == 200, "the change applies at once"

    audit = (await env.client.get("/admin/audit", headers=ADMIN)).json()["data"]
    assert audit[0]["action"] == "key.update"
    assert audit[0]["detail"] == {"rpm": 100, "daily_budget_usd": None}


async def test_key_changes_are_checked(env: Env) -> None:
    key = await env.new_key()
    key_id = key_id_of(key)
    bad = [
        {"rpm": None},
        {"team": "other"},
        {"sample_rate": 1.5},
        {"sensitive": True},
    ]
    for body in bad:
        response = await env.client.patch(f"/admin/keys/{key_id}", json=body, headers=ADMIN)
        assert response.status_code == 400, body
    unknown = await env.client.patch("/admin/keys/000000000000", json={"rpm": 5}, headers=ADMIN)
    assert unknown.status_code == 404
    await env.client.post(f"/admin/keys/{key_id}/revoke", headers=ADMIN)
    revoked = await env.client.patch(f"/admin/keys/{key_id}", json={"rpm": 5}, headers=ADMIN)
    assert revoked.status_code == 404


# ---- content samples -------------------------------------------------------------------


def test_sample_draw_is_stable_and_spread() -> None:
    import uuid

    ids = ["req_" + uuid.uuid4().hex for _ in range(4000)]
    draws = [sample_draw(i) for i in ids]
    assert all(0 <= d < 1 for d in draws)
    assert sample_draw(ids[0]) == sample_draw(ids[0])
    share = sum(d < 0.25 for d in draws) / len(draws)
    assert 0.2 < share < 0.3


async def test_samples_keep_redacted_content_for_keys_that_opt_in(env: Env) -> None:
    await env.control("fake-a", mode="echo")
    key = await env.new_key(sample_rate=1.0)
    headers = {
        "X-Switchyard-Task": "ensemble.architect.architecture",
        "X-Switchyard-Session": "run:7",
    }
    plain = await env.chat(key, content="mail jane@example.com about the plan", headers=headers)
    assert plain.status_code == 200
    streamed = await env.chat(
        key, content="call 505-555-0199 tonight", stream=True, headers=headers
    )
    assert sse_events(streamed)[-1] == "[DONE]"
    quiet = await env.new_key()
    await env.chat(quiet, content="not kept")
    await env.flush()

    kept = (await env.client.get("/admin/samples", headers=ADMIN)).json()["data"]
    assert len(kept) == 2, "only the opted-in key's requests are kept"
    by_text = {json.loads(s["messages"])[0]["content"]: s for s in kept}
    first = by_text["mail [EMAIL] about the plan"]
    assert first["response"] == "mail [EMAIL] about the plan", "the echoed answer is redacted too"
    assert first["task"] == "ensemble.architect.architecture"
    assert first["session"] == "run:7"
    assert first["redactions"] == 2
    second = by_text["call [PHONE] tonight"]
    assert second["response"] == "call [PHONE] tonight", "a streamed answer is kept whole"
    assert "jane@example.com" not in json.dumps(kept)

    only_task = await env.client.get(
        "/admin/samples", params={"task": "nothing-here"}, headers=ADMIN
    )
    assert only_task.json()["data"] == []
    metrics = (await env.client.get("/metrics")).text
    assert "switchyard_samples_kept_total 2.0" in metrics


async def test_sensitive_keys_never_keep_samples(env: Env) -> None:
    refused = await env.client.post(
        "/admin/keys",
        json={"name": "caduceus", "team": "health", "sensitive": True, "sample_rate": 0.5},
        headers=ADMIN,
    )
    assert refused.status_code == 400
    key = await env.new_key(sensitive=True)
    changed = await env.client.patch(
        f"/admin/keys/{key_id_of(key)}", json={"sample_rate": 0.5}, headers=ADMIN
    )
    assert changed.status_code == 400


async def test_samples_can_be_turned_on_deleted_and_expire(env: Env) -> None:
    key = await env.new_key()
    key_id = key_id_of(key)
    await env.chat(key)
    on = await env.client.patch(f"/admin/keys/{key_id}", json={"sample_rate": 1}, headers=ADMIN)
    assert on.status_code == 200
    for _ in range(3):
        await env.chat(key)
    await env.flush()
    assert len((await env.client.get("/admin/samples", headers=ADMIN)).json()["data"]) == 3

    store = env.gateway.store
    old = next(iter(store.samples.values()))  # type: ignore[attr-defined]
    old.ts = utcnow() - timedelta(days=31)
    assert await env.gateway.purge_samples() == 1

    deleted = await env.client.delete("/admin/samples", params={"key_id": key_id}, headers=ADMIN)
    assert deleted.json() == {"key_id": key_id, "deleted": 2}
    audit = (await env.client.get("/admin/audit", headers=ADMIN)).json()["data"]
    assert audit[0]["action"] == "samples.delete" and audit[0]["detail"] == {"deleted": 2}


async def test_long_content_is_cut_and_marked(tmp_path: Path) -> None:
    async with running_env(tmp_path, sample_max_chars=40) as env:
        key = await env.new_key(sample_rate=1)
        await env.chat(key, content="a long prompt " * 20)
        await env.flush()
        (kept,) = (await env.client.get("/admin/samples", headers=ADMIN)).json()["data"]
        assert kept["truncated"] is True
        assert len(kept["messages"]) == 40
