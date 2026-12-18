"""Test harness: the gateway in process, with two fake providers behind it.

Nothing listens on a port. The gateway reaches the fakes through httpx's ASGI transport,
and the tests reach the gateway the same way. One caveat: that transport buffers whole
responses, so streams arrive all at once in tests. The drills in scripts/ cover real
streaming over the network.
"""

from __future__ import annotations

import contextlib
import copy
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fake_provider import create_app as create_fake
from fastapi import FastAPI
from switchyard_gateway.app import create_app
from switchyard_gateway.config import GatewayConfig, Settings
from switchyard_gateway.service import Gateway
from switchyard_gateway.store import MemoryStore, Store

ADMIN_TOKEN = "test-admin-token"
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

BASE_CONFIG: dict[str, Any] = {
    "providers": {
        "fake-a": {
            "kind": "openai",
            "base_url": "http://fake-a/v1",
            "timeouts": {"connect": 1, "first_token": 1, "total": 2},
            "max_retries": 1,
        },
        "fake-b": {
            "kind": "openai",
            "base_url": "http://fake-b/v1",
            "timeouts": {"connect": 1, "first_token": 1, "total": 2},
            "max_retries": 1,
        },
    },
    "routes": {
        "default": {
            "targets": [
                {"provider": "fake-a", "model": "fake-small"},
                {"provider": "fake-b", "model": "fake-small"},
            ]
        },
        "only-a": {"targets": [{"provider": "fake-a", "model": "fake-small"}]},
    },
    "pricing": {
        "fake-a/fake-small": {"input_per_mtok": 1.0, "output_per_mtok": 2.0},
        "fake-b/fake-small": {"input_per_mtok": 0.5, "output_per_mtok": 1.0},
    },
    "breaker": {"failure_threshold": 3, "cooldown_seconds": 60},
}


def config_with(**changes: Any) -> dict[str, Any]:
    config = copy.deepcopy(BASE_CONFIG)
    for path, value in changes.items():
        node = config
        parts = path.split("__")
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
    return config


@dataclass
class Env:
    app: FastAPI
    client: httpx.AsyncClient
    store: Store
    fake_clients: dict[str, httpx.AsyncClient]

    @property
    def gateway(self) -> Gateway:
        return self.app.state.gateway

    async def new_key(self, **spec: Any) -> str:
        response = await self.client.post(
            "/admin/keys", json={"name": "test", "team": "tests", **spec}, headers=ADMIN
        )
        assert response.status_code == 201, response.text
        return response.json()["api_key"]

    async def control(self, fake: str, **settings: Any) -> None:
        response = await self.fake_clients[fake].post("/control", json=settings)
        assert response.status_code == 200, response.text

    async def usage(self, fake: str) -> dict[str, Any]:
        return (await self.fake_clients[fake].get("/usage")).json()

    async def chat(
        self,
        key: str,
        model: str = "default",
        content: str = "hello there",
        headers: dict[str, str] | None = None,
        **body: Any,
    ) -> httpx.Response:
        payload = {"model": model, "messages": [{"role": "user", "content": content}], **body}
        return await self.client.post(
            "/v1/chat/completions",
            json=payload,
            headers={"Authorization": f"Bearer {key}", **(headers or {})},
        )

    async def flush(self) -> None:
        response = await self.client.post("/admin/flush", headers=ADMIN)
        assert response.status_code == 200, response.text


@contextlib.asynccontextmanager
async def running_env(
    tmp_path: Path,
    config: dict[str, Any] | None = None,
    store: Store | None = None,
    **settings_changes: Any,
) -> AsyncIterator[Env]:
    fakes = {"fake-a": create_fake("fake-a"), "fake-b": create_fake("fake-b")}
    settings_values: dict[str, Any] = {
        "admin_token": ADMIN_TOKEN,
        "request_log_dir": tmp_path / "request-logs",
        "ledger_flush_seconds": 3600,
        "request_log_flush_seconds": 3600,
        "cache_refresh_seconds": 3600,
        "heartbeat_seconds": 3600,
        "startup_timeout_seconds": 5,
    }
    settings_values.update(settings_changes)
    settings = Settings(**settings_values)
    store = store or MemoryStore()
    transports: dict[str, httpx.AsyncBaseTransport] = {
        name: httpx.ASGITransport(app=fake) for name, fake in fakes.items()
    }
    app = create_app(
        settings=settings,
        config=GatewayConfig.model_validate(config or BASE_CONFIG),
        store=store,
        transports=transports,
    )
    fake_clients = {
        name: httpx.AsyncClient(transport=httpx.ASGITransport(app=fake), base_url=f"http://{name}")
        for name, fake in fakes.items()
    }
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://gateway"
            ) as client,
        ):
            yield Env(app=app, client=client, store=store, fake_clients=fake_clients)
    finally:
        for fake_client in fake_clients.values():
            await fake_client.aclose()


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    async with running_env(tmp_path) as running:
        yield running


def sse_events(response: httpx.Response) -> list[Any]:
    """The data payloads of a server-sent event stream, JSON-decoded where possible."""
    events: list[Any] = []
    for line in response.text.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        events.append(data if data == "[DONE]" else json.loads(data))
    return events
