"""The gateway's HTTP API end to end, against fake providers."""

from __future__ import annotations

import pyarrow.parquet as pq
import pytest
from switchyard_gateway.app import create_app
from switchyard_gateway.config import GatewayConfig, Settings
from switchyard_gateway.store import MemoryStore, StoreUnavailable

from .conftest import ADMIN, BASE_CONFIG, Env, config_with, running_env, sse_events

# ---- the happy path --------------------------------------------------------------------


async def test_chat_completion(env: Env) -> None:
    key = await env.new_key()
    response = await env.chat(key)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["choices"][0]["message"]["content"]
    assert body["usage"]["completion_tokens"] == 16
    h = response.headers
    assert h["x-switchyard-route"] == "default"
    assert h["x-switchyard-provider"] == "fake-a"
    assert h["x-switchyard-model"] == "fake-small"
    assert h["x-switchyard-fallbacks"] == "0"
    assert h["x-switchyard-cache"] == "miss"
    assert h["x-switchyard-request-id"].startswith("req_")
    assert h["x-switchyard-policy-version"].startswith("static-")
    # 2 input words at $1/M plus 16 output words at $2/M
    assert float(h["x-switchyard-cost-usd"]) == pytest.approx(0.000034)


async def test_direct_provider_model(env: Env) -> None:
    key = await env.new_key()
    response = await env.chat(key, model="fake-b/fake-small")
    assert response.status_code == 200
    assert response.headers["x-switchyard-route"] == "direct"
    assert response.headers["x-switchyard-provider"] == "fake-b"


async def test_unpriced_models_cannot_be_called(env: Env) -> None:
    key = await env.new_key()
    response = await env.chat(key, model="fake-b/expensive-unlisted-model")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "model_not_priced"
    assert (await env.usage("fake-b"))["requests"] == 0


async def test_models_list_follows_the_allowlist(env: Env) -> None:
    narrow = await env.new_key(allowed_models=["default"])
    response = await env.client.get("/v1/models", headers={"Authorization": f"Bearer {narrow}"})
    assert [m["id"] for m in response.json()["data"]] == ["default"]
    assert (await env.client.get("/v1/models")).status_code == 401


async def test_health_and_readiness(env: Env) -> None:
    assert (await env.client.get("/healthz")).json() == {"status": "ok"}
    ready = await env.client.get("/readyz")
    assert ready.status_code == 200 and ready.json()["keys_loaded"] is True


# ---- refusals --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "authorization",
    [None, "Bearer nonsense", "Bearer sk-sy-000000000000.secret", "Basic abc"],
)
async def test_bad_keys_are_refused(env: Env, authorization: str | None) -> None:
    headers = {"Authorization": authorization} if authorization else {}
    response = await env.client.post(
        "/v1/chat/completions",
        json={"model": "default", "messages": [{"role": "user", "content": "hi"}]},
        headers=headers,
    )
    assert response.status_code == 401
    assert response.json()["error"]["type"] == "authentication_error"


async def test_wrong_secret_is_refused(env: Env) -> None:
    key = await env.new_key()
    response = await env.chat(key[:-2] + ("aa" if not key.endswith("aa") else "bb"))
    assert response.status_code == 401


async def test_revoked_key_stops_working(env: Env) -> None:
    key = await env.new_key()
    key_id = key.removeprefix("sk-sy-").split(".")[0]
    assert (await env.chat(key)).status_code == 200
    revoke = await env.client.post(f"/admin/keys/{key_id}/revoke", headers=ADMIN)
    assert revoke.status_code == 200
    assert (await env.chat(key)).status_code == 401


async def test_unknown_model(env: Env) -> None:
    key = await env.new_key()
    response = await env.chat(key, model="no-such-route")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


async def test_model_allowlist(env: Env) -> None:
    key = await env.new_key(allowed_models=["only-a", "fake-b/*"])
    assert (await env.chat(key, model="default")).status_code == 403
    assert (await env.chat(key, model="only-a")).status_code == 200
    assert (await env.chat(key, model="fake-b/fake-small")).status_code == 200


async def test_malformed_requests(env: Env) -> None:
    key = await env.new_key()
    auth = {"Authorization": f"Bearer {key}"}
    not_json = await env.client.post("/v1/chat/completions", content=b"{nope", headers=auth)
    assert not_json.status_code == 400
    assert not_json.json()["error"]["code"] == "invalid_json"
    no_messages = await env.client.post(
        "/v1/chat/completions", json={"model": "default", "messages": []}, headers=auth
    )
    assert no_messages.status_code == 400
    two_choices = await env.chat(key, n=2)
    assert two_choices.status_code == 400


async def test_request_size_limit(tmp_path) -> None:  # type: ignore[no-untyped-def]
    async with running_env(tmp_path, max_request_bytes=2_000) as env:
        key = await env.new_key()
        response = await env.chat(key, content="x" * 5_000)
        assert response.status_code == 413
        assert response.json()["error"]["code"] == "request_too_large"


async def test_concurrency_cap(tmp_path) -> None:  # type: ignore[no-untyped-def]
    async with running_env(tmp_path, max_concurrency=0) as env:
        key = await env.new_key()
        response = await env.chat(key)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "overloaded"
        assert response.headers["retry-after"] == "1"


async def test_rate_limit(env: Env) -> None:
    key = await env.new_key(rpm=2)
    assert (await env.chat(key)).status_code == 200
    assert (await env.chat(key)).status_code == 200
    limited = await env.chat(key)
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "rate_limit_exceeded"
    assert int(limited.headers["retry-after"]) >= 1
    await env.flush()
    assert len(env.store.requests) == 2, "refused requests are not written to the ledger"


async def test_daily_budget(env: Env) -> None:
    key = await env.new_key(daily_budget_usd=0.00003)
    first = await env.chat(key)
    assert first.status_code == 200
    second = await env.chat(key)
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "budget_exceeded"


# ---- retries, fallback and the circuit breaker -----------------------------------------


async def test_falls_back_when_the_primary_fails(env: Env) -> None:
    await env.control("fake-a", mode="error", error_status=503)
    key = await env.new_key()
    response = await env.chat(key)
    assert response.status_code == 200
    assert response.headers["x-switchyard-provider"] == "fake-b"
    assert response.headers["x-switchyard-fallbacks"] == "1"
    assert (await env.usage("fake-a"))["errors"] == 2, "one try plus one retry"


async def test_client_errors_do_not_fall_back(env: Env) -> None:
    await env.control("fake-a", mode="error", error_status=400)
    key = await env.new_key()
    response = await env.chat(key)
    assert response.status_code == 400
    assert (await env.usage("fake-a"))["errors"] == 1
    assert (await env.usage("fake-b"))["requests"] == 0


async def test_misconfigured_target_falls_back_without_retrying(env: Env) -> None:
    await env.control("fake-a", mode="error", error_status=401)
    key = await env.new_key()
    response = await env.chat(key)
    assert response.status_code == 200
    assert response.headers["x-switchyard-provider"] == "fake-b"
    assert (await env.usage("fake-a"))["errors"] == 1


async def test_circuit_opens_and_skips_the_failing_provider(env: Env) -> None:
    await env.control("fake-a", mode="error")
    key = await env.new_key()
    for _ in range(5):
        response = await env.chat(key)
        assert response.status_code == 200
        assert response.headers["x-switchyard-provider"] == "fake-b"
    assert (await env.usage("fake-a"))["errors"] == 3, "the circuit opened after 3 failures"
    metrics = (await env.client.get("/metrics")).text
    assert 'switchyard_circuit_open{provider="fake-a"} 1.0' in metrics


async def test_every_target_failing(env: Env) -> None:
    await env.control("fake-a", mode="error")
    await env.control("fake-b", mode="error")
    key = await env.new_key()
    response = await env.chat(key)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "all_targets_failed"
    await env.flush()
    (record,) = env.store.requests.values()
    assert record.outcome == "error" and record.status == 502 and record.fallbacks == 1
    await env.control("fake-a", mode="ok")
    assert (await env.chat(key)).status_code == 200
    metrics = (await env.client.get("/metrics")).text
    assert 'switchyard_sli_requests_total{result="bad",route="default"} 1.0' in metrics
    assert 'switchyard_sli_requests_total{result="good",route="default"} 1.0' in metrics


async def test_timeouts(tmp_path) -> None:  # type: ignore[no-untyped-def]
    config = config_with()
    for provider in config["providers"].values():
        provider["timeouts"] = {"connect": 0.2, "first_token": 0.2, "total": 0.2}
        provider["max_retries"] = 0
    async with running_env(tmp_path, config=config) as env:
        await env.control("fake-a", mode="hang")
        await env.control("fake-b", mode="hang")
        key = await env.new_key()
        response = await env.chat(key)
        assert response.status_code == 504
        assert response.json()["error"]["code"] == "upstream_timeout"
        streamed = await env.chat(key, stream=True)
        assert streamed.status_code == 504


# ---- streaming -------------------------------------------------------------------------


async def test_streaming(env: Env) -> None:
    key = await env.new_key()
    response = await env.chat(key, stream=True)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = sse_events(response)
    assert events[-1] == "[DONE]"
    text = "".join(e["choices"][0]["delta"].get("content", "") for e in events[:-1] if e["choices"])
    assert len(text.split()) == 16
    assert not any("usage" in e for e in events[:-1]), "no usage chunk unless asked for"
    await env.flush()
    (record,) = env.store.requests.values()
    assert record.stream and record.outcome == "ok"
    assert (record.input_tokens, record.output_tokens) == (2, 16)
    assert not record.usage_estimated, "the gateway asked the provider for usage"


async def test_streaming_with_usage_requested(env: Env) -> None:
    key = await env.new_key()
    response = await env.chat(key, stream=True, stream_options={"include_usage": True})
    usage_events = [e for e in sse_events(response)[:-1] if "usage" in e]
    assert usage_events and usage_events[0]["usage"]["completion_tokens"] == 16


async def test_streaming_falls_back_before_the_first_token(env: Env) -> None:
    await env.control("fake-a", mode="error")
    key = await env.new_key()
    response = await env.chat(key, stream=True)
    assert response.status_code == 200
    assert response.headers["x-switchyard-provider"] == "fake-b"
    assert sse_events(response)[-1] == "[DONE]"


async def test_stream_cut_short_ends_with_an_error_event(env: Env) -> None:
    await env.control("fake-a", drop_stream_after=3)
    key = await env.new_key()
    response = await env.chat(key, stream=True)
    events = sse_events(response)
    assert "error" in events[-1]
    await env.flush()
    (record,) = env.store.requests.values()
    assert record.outcome == "stream_error"
    assert record.usage_estimated, "the provider never sent usage, so it was estimated"


async def test_usage_is_estimated_when_the_provider_reports_none(env: Env) -> None:
    await env.control("fake-a", report_usage=False)
    key = await env.new_key()
    assert (await env.chat(key)).status_code == 200
    await env.flush()
    (record,) = env.store.requests.values()
    assert record.usage_estimated and record.output_tokens > 0


# ---- cache, redaction, sensitive keys --------------------------------------------------


async def test_cache_hit_at_temperature_zero(env: Env) -> None:
    key = await env.new_key()
    first = await env.chat(key, temperature=0)
    second = await env.chat(key, temperature=0)
    assert first.headers["x-switchyard-cache"] == "miss"
    assert second.headers["x-switchyard-cache"] == "hit"
    assert second.headers["x-switchyard-cost-usd"] == "0.00000000"
    assert second.json() == first.json()
    assert (await env.usage("fake-a"))["requests"] == 1


async def test_cache_is_per_key_and_skips_sampled_requests(env: Env) -> None:
    one, two = await env.new_key(), await env.new_key()
    await env.chat(one, temperature=0)
    assert (await env.chat(two, temperature=0)).headers["x-switchyard-cache"] == "miss"
    await env.chat(one, temperature=0.7)
    assert (await env.chat(one, temperature=0.7)).headers["x-switchyard-cache"] == "miss"


async def test_sensitive_keys_skip_cache_and_prompt_hash(env: Env) -> None:
    key = await env.new_key(sensitive=True)
    await env.chat(key, temperature=0)
    second = await env.chat(key, temperature=0)
    assert second.headers["x-switchyard-cache"] == "miss"
    await env.flush()
    assert all(r.prompt_hash == "" for r in env.store.requests.values())


async def test_redaction_masks_identifiers_before_they_leave(env: Env) -> None:
    await env.control("fake-a", mode="echo")
    key = await env.new_key(redact=True)
    response = await env.chat(key, content="write to jane@example.com or call 505-555-0199")
    content = response.json()["choices"][0]["message"]["content"]
    assert "jane@example.com" not in content and "555-0199" not in content
    assert "[EMAIL]" in content and "[PHONE]" in content


async def test_task_tag_is_recorded(env: Env) -> None:
    key = await env.new_key()
    await env.chat(key, headers={"X-Switchyard-Task": "Ticket Triage"})
    await env.flush()
    (record,) = env.store.requests.values()
    assert record.task == "ticket-triage"


# ---- accounting ------------------------------------------------------------------------


async def test_ledger_matches_what_providers_billed(env: Env) -> None:
    await env.control("fake-a", error_rate=0.3)
    key = await env.new_key()
    for i in range(30):
        response = await env.chat(
            key, content=f"request number {i} " + "word " * (i % 5), stream=i % 3 == 0
        )
        assert response.status_code == 200
    await env.flush()
    summary = (await env.client.get("/admin/ledger/summary", headers=ADMIN)).json()
    billed = {name: await env.usage(name) for name in ("fake-a", "fake-b")}
    assert summary["totals"]["requests"] == 30
    assert summary["totals"]["input_tokens"] == sum(u["prompt_tokens"] for u in billed.values())
    assert summary["totals"]["output_tokens"] == sum(
        u["completion_tokens"] for u in billed.values()
    )
    for row in summary["by_model"]:
        assert row["requests"] == billed[row["provider"]]["requests"]


async def test_request_log_holds_metadata_and_no_text(env: Env) -> None:
    key = await env.new_key()
    secret_text = "the launch code is purple-elephant"
    await env.chat(key, content=secret_text)
    await env.flush()
    files = list(env.gateway.request_log.directory.rglob("*.parquet"))
    assert len(files) == 1
    assert "date=" in str(files[0]) and "hour=" in str(files[0])
    table = pq.read_table(files[0])
    assert table.num_rows == 1
    assert "prompt_hash" in table.column_names
    assert not any("content" in name or "message" in name for name in table.column_names)
    assert b"purple-elephant" not in files[0].read_bytes()


async def test_metrics(env: Env) -> None:
    key = await env.new_key()
    await env.chat(key)
    text = (await env.client.get("/metrics")).text
    assert "switchyard_requests_total" in text
    key_id = key.removeprefix("sk-sy-").split(".")[0]
    assert key_id not in text, "key ids never become metric labels"


async def test_metrics_token(tmp_path) -> None:  # type: ignore[no-untyped-def]
    async with running_env(tmp_path, metrics_token="m-token") as env:
        assert (await env.client.get("/metrics")).status_code == 401
        ok = await env.client.get("/metrics", headers={"Authorization": "Bearer m-token"})
        assert ok.status_code == 200


@pytest.mark.parametrize("bind", [None, "", "127.0.0.1", "[::1]", "localhost"])
def test_the_printed_admin_token_is_fine_on_this_machine_alone(bind: str | None) -> None:
    settings = Settings(admin_token="local-admin-token", bind=bind)
    assert settings.open_too_wide() is None


@pytest.mark.parametrize("bind", ["0.0.0.0", "100.101.102.103", "[::]", "my-server"])  # noqa: S104
def test_no_start_with_printed_or_missing_tokens_where_others_can_reach_it(bind: str) -> None:
    def starting(**tokens: str) -> str:
        with pytest.raises(SystemExit) as stopped:
            create_app(Settings(bind=bind, **tokens), GatewayConfig.model_validate(BASE_CONFIG))
        return str(stopped.value)

    both = starting(admin_token="local-admin-token")
    assert "SWITCHYARD_ADMIN_TOKEN and SWITCHYARD_METRICS_TOKEN" in both
    metrics_only = starting(admin_token="a-token-of-my-own")
    assert "SWITCHYARD_ADMIN_TOKEN" not in metrics_only
    assert "SWITCHYARD_METRICS_TOKEN" in metrics_only
    admin_only = starting(admin_token="local-admin-token", metrics_token="m-token")
    assert "SWITCHYARD_METRICS_TOKEN" not in admin_only
    own = Settings(bind=bind, admin_token="a-token-of-my-own", metrics_token="m-token")
    assert own.open_too_wide() is None
    no_admin_api = Settings(bind=bind, metrics_token="m-token")
    assert no_admin_api.open_too_wide() is None


# ---- degraded mode ---------------------------------------------------------------------


async def test_degraded_mode_keeps_cached_keys_working(env: Env) -> None:
    key = await env.new_key()
    assert (await env.chat(key)).status_code == 200
    store = env.store
    assert isinstance(store, MemoryStore)
    store.failing = True
    with pytest.raises(StoreUnavailable):
        await env.gateway.keys.refresh()
    assert env.gateway.keys.degraded
    assert (await env.chat(key)).status_code == 200, "cached key still works"
    stranger = "sk-sy-abcdefabcdef.unknownsecret"
    unknown = await env.chat(stranger)
    assert unknown.status_code == 503
    assert unknown.json()["error"]["code"] == "key_store_unavailable"
    assert len(env.gateway.ledger) == 2, "records wait in memory while the store is down"
    store.failing = False
    await env.flush()
    assert len(store.requests) == 2


# ---- admin API -------------------------------------------------------------------------


async def test_admin_api_is_off_without_a_token(tmp_path) -> None:  # type: ignore[no-untyped-def]
    async with running_env(tmp_path, admin_token=None) as env:
        response = await env.client.get("/admin/keys", headers=ADMIN)
        assert response.status_code == 404


async def test_admin_api_needs_the_token(env: Env) -> None:
    assert (await env.client.get("/admin/keys")).status_code == 401
    wrong = await env.client.get("/admin/keys", headers={"Authorization": "Bearer wrong"})
    assert wrong.status_code == 401


async def test_admin_keys_and_audit(env: Env) -> None:
    created = await env.client.post(
        "/admin/keys",
        json={"name": "ensemble", "team": "agents", "rpm": 120, "daily_budget_usd": 5},
        headers=ADMIN,
    )
    assert created.status_code == 201
    key_id = created.json()["key"]["key_id"]
    listing = (await env.client.get("/admin/keys", headers=ADMIN)).json()["data"]
    assert [k["key_id"] for k in listing] == [key_id]
    assert "secret_hash" not in listing[0] and "salt" not in listing[0]
    assert (await env.client.post(f"/admin/keys/{key_id}/revoke", headers=ADMIN)).status_code == 200
    again = await env.client.post(f"/admin/keys/{key_id}/revoke", headers=ADMIN)
    assert again.status_code == 404
    bad_id = await env.client.post("/admin/keys/../revoke", headers=ADMIN)
    assert bad_id.status_code == 404
    audit = (await env.client.get("/admin/audit", headers=ADMIN)).json()["data"]
    assert [entry["action"] for entry in audit] == ["key.revoke", "key.create"]
    assert created.json()["api_key"] not in str(audit)


async def test_admin_rejects_bad_key_specs(env: Env) -> None:
    response = await env.client.post(
        "/admin/keys", json={"name": "x", "team": "bad team!", "rpm": 0}, headers=ADMIN
    )
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"
