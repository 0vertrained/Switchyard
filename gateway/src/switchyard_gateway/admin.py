"""The admin API: keys, spend and the audit log.

Off unless SWITCHYARD_ADMIN_TOKEN is set; every route then needs that token as a bearer
token. Every change is written to the audit log, which the database keeps append-only.
"""

from __future__ import annotations

import hmac
import re
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from . import keys as keylib
from .records import utcnow
from .service import Gateway
from .store import StoreUnavailable

_KEY_ID = re.compile(r"^[0-9a-f]{12}$")


class NewKey(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    team: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")
    allowed_models: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    rpm: int = Field(default=600, ge=1, le=1_000_000)
    daily_budget_usd: float | None = Field(default=None, ge=0)
    sensitive: bool = False
    redact: bool = False


def _unavailable(exc: StoreUnavailable) -> HTTPException:
    return HTTPException(503, f"the store is unavailable: {exc}")


def require_admin(request: Request, authorization: Annotated[str | None, Header()] = None) -> str:
    expected = request.app.state.gateway.settings.admin_token
    if not expected:
        raise HTTPException(404, "not found")
    presented = keylib.bearer_token(authorization)
    if presented is None or not hmac.compare_digest(presented.encode(), expected.encode()):
        raise HTTPException(401, "admin token required")
    return "admin"


# Declared at module level: FastAPI resolves these annotations by name.
Actor = Annotated[str, Depends(require_admin)]


def admin_router(gateway: Gateway) -> APIRouter:
    router = APIRouter(prefix="/admin")

    @router.post("/keys", status_code=201)
    async def create_key(spec: NewKey, actor: Actor) -> dict[str, Any]:
        record, plaintext = keylib.new_key(
            name=spec.name,
            team=spec.team,
            allowed_models=spec.allowed_models,
            rpm=spec.rpm,
            daily_budget_usd=spec.daily_budget_usd,
            sensitive=spec.sensitive,
            redact=spec.redact,
        )
        try:
            await gateway.store.create_key(record, actor)
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        gateway.keys.remember(record)
        return {
            "api_key": plaintext,
            "key": record.public_view(),
            "note": "Store this key now. Switchyard keeps only a hash and cannot show it again.",
        }

    @router.get("/keys")
    async def list_keys(actor: Actor) -> dict[str, Any]:
        try:
            records = await gateway.store.list_keys()
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        return {"data": [r.public_view() for r in records]}

    @router.post("/keys/{key_id}/revoke")
    async def revoke_key(key_id: str, actor: Actor) -> dict[str, Any]:
        if not _KEY_ID.match(key_id):
            raise HTTPException(404, "no such key")
        try:
            revoked = await gateway.store.revoke_key(key_id, actor)
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        if not revoked:
            raise HTTPException(404, "no such active key")
        gateway.keys.forget(key_id)
        return {"key_id": key_id, "revoked": True}

    @router.get("/ledger/summary")
    async def ledger_summary(
        actor: Actor,
        day: Annotated[date | None, Query()] = None,
        key_id: Annotated[list[str] | None, Query(max_length=100)] = None,
    ) -> dict[str, Any]:
        day = day or utcnow().date()
        try:
            rows = await gateway.store.usage_summary(day, key_id)
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        totals = {
            "requests": sum(r["requests"] for r in rows),
            "input_tokens": sum(r["input_tokens"] for r in rows),
            "output_tokens": sum(r["output_tokens"] for r in rows),
            "cost_usd": round(sum(r["cost_usd"] for r in rows), 8),
        }
        return {
            "day": day.isoformat(),
            "by_model": rows,
            "totals": totals,
            "unflushed_records": len(gateway.ledger),
        }

    @router.post("/flush")
    async def flush(actor: Actor) -> dict[str, Any]:
        """Write queued ledger records and request logs now, rather than on the timer."""
        try:
            written = await gateway.ledger.flush()
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        files = await gateway.request_log.flush()
        return {"ledger_records_written": written, "request_log_files": len(files)}

    @router.get("/audit")
    async def audit(
        actor: Actor, limit: Annotated[int, Query(ge=1, le=1000)] = 100
    ) -> dict[str, Any]:
        try:
            entries = await gateway.store.list_audit(limit)
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        return {"data": entries}

    return router
