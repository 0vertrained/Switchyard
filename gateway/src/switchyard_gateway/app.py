"""Builds the FastAPI app: the OpenAI-compatible API, health checks, metrics and admin."""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from . import keys as keylib
from .admin import admin_router
from .config import GatewayConfig, Settings, load_config
from .models import error_body
from .providers import build_provider
from .routing import visible_models
from .service import Gateway, GatewayError
from .store import Store, open_store
from .telemetry import Metrics, setup_tracing

_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    405: "invalid_request_error",
    422: "invalid_request_error",
    503: "service_unavailable",
}


def create_app(
    settings: Settings | None = None,
    config: GatewayConfig | None = None,
    store: Store | None = None,
    transports: dict[str, httpx.AsyncBaseTransport] | None = None,
) -> FastAPI:
    settings = settings or Settings()
    if problem := settings.open_too_wide():
        raise SystemExit(f"The gateway did not start. {problem}.")
    config = config or load_config(settings.config_path)
    store = store or open_store(settings.database_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await gateway.start()
        try:
            yield
        finally:
            await gateway.stop()

    app = FastAPI(
        title="Switchyard gateway",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    setup_tracing(app)  # before any HTTP client exists, so upstream calls are traced too

    metrics = Metrics()
    providers = {
        name: build_provider(name, provider, (transports or {}).get(name))
        for name, provider in config.providers.items()
    }
    gateway = Gateway(settings, config, store, providers, metrics)
    app.state.gateway = gateway

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        type_ = _ERROR_TYPES.get(exc.status_code, "api_error")
        return JSONResponse(
            error_body(str(exc.detail), type_),
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        first: dict[str, Any] = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", ()))
        message = f"invalid request: {where}: {first.get('msg', 'invalid value')}"
        return JSONResponse(error_body(message, "invalid_request_error"), status_code=400)

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        return await gateway.handle_chat(request)

    @app.post("/v1/batches")
    async def create_batch(request: Request) -> Response:
        return await gateway.batches.submit(request)

    @app.get("/v1/batches/{batch_id}")
    async def read_batch(request: Request, batch_id: str) -> Response:
        return await gateway.batches.get(request, batch_id)

    @app.delete("/v1/batches/{batch_id}")
    async def delete_batch(request: Request, batch_id: str) -> Response:
        return await gateway.batches.delete(request, batch_id)

    @app.get("/v1/models")
    async def list_models(request: Request) -> Response:
        try:
            key = await gateway.authenticate(request.headers.get("authorization"))
        except GatewayError as err:
            return err.response("none")
        names = visible_models(config, key.allowed_models)
        return JSONResponse(
            {
                "object": "list",
                "data": [
                    {"id": name, "object": "model", "created": 0, "owned_by": "switchyard"}
                    for name in names
                ],
            }
        )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        ok, detail = gateway.ready()
        return JSONResponse(
            {"status": "ready" if ok else "not_ready", **detail}, status_code=200 if ok else 503
        )

    @app.get("/metrics")
    async def prometheus_metrics(request: Request) -> Response:
        expected = settings.metrics_token
        if expected:
            presented = keylib.bearer_token(request.headers.get("authorization")) or ""
            if not hmac.compare_digest(presented.encode(), expected.encode()):
                return JSONResponse(
                    error_body("metrics token required", "authentication_error"), status_code=401
                )
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    app.include_router(admin_router(gateway))
    return app
