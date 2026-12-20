"""The admin API: keys, spend, content samples and the audit log.

Off unless SWITCHYARD_ADMIN_TOKEN is set; every route then needs that token as a bearer
token. Every change is written to the audit log, which the database keeps append-only.
"""

from __future__ import annotations

import hmac
import re
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import keys as keylib
from .records import utcnow
from .service import Gateway
from .store import StoreUnavailable

_KEY_ID = re.compile(r"^[0-9a-f]{12}$")
_SESSION = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


class NewKey(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    team: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")
    allowed_models: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    rpm: int = Field(default=600, ge=1, le=1_000_000)
    daily_budget_usd: float | None = Field(default=None, ge=0)
    sensitive: bool = False
    redact: bool = False
    sample_rate: float = Field(default=0.0, ge=0, le=1)

    @model_validator(mode="after")
    def _sensitive_keys_keep_no_content(self) -> NewKey:
        if self.sensitive and self.sample_rate > 0:
            raise ValueError("a sensitive key cannot keep content samples")
        return self


class KeyChange(BaseModel):
    """The limits of an existing key. Fields left out stay as they are."""

    model_config = ConfigDict(extra="forbid")

    allowed_models: list[str] | None = Field(default=None, min_length=1, max_length=100)
    rpm: int | None = Field(default=None, ge=1, le=1_000_000)
    daily_budget_usd: float | None = Field(default=None, ge=0)
    sample_rate: float | None = Field(default=None, ge=0, le=1)
    redact: bool | None = None

    def changes(self) -> dict[str, Any]:
        # A budget can be set to null to remove it; the others cannot be null.
        out = {name: getattr(self, name) for name in self.model_fields_set}
        for name in ("allowed_models", "rpm", "sample_rate", "redact"):
            if name in out and out[name] is None:
                raise ValueError(f"{name} cannot be null")
        return out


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
        record.sample_rate = spec.sample_rate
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

    @router.patch("/keys/{key_id}")
    async def change_key(key_id: str, change: KeyChange, actor: Actor) -> dict[str, Any]:
        if not _KEY_ID.match(key_id):
            raise HTTPException(404, "no such key")
        try:
            changes = change.changes()
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            current = await gateway.store.get_key(key_id)
            if current is not None and current.sensitive and changes.get("sample_rate", 0) > 0:
                raise HTTPException(400, "a sensitive key cannot keep content samples")
            record = await gateway.store.update_key(key_id, changes, actor)
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        if record is None:
            raise HTTPException(404, "no such active key")
        gateway.keys.remember(record)
        return {"key": record.public_view()}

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

    @router.get("/ledger/tasks")
    async def ledger_tasks(
        actor: Actor,
        day: Annotated[date | None, Query()] = None,
        key_id: Annotated[list[str] | None, Query(max_length=100)] = None,
    ) -> dict[str, Any]:
        """Requests, billed tokens, cost and latency for each task tag on one day."""
        day = day or utcnow().date()
        try:
            rows = await gateway.store.tasks_summary(day, key_id)
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        return {"day": day.isoformat(), "data": rows}

    @router.get("/ledger/sessions")
    async def ledger_sessions(
        actor: Actor,
        day: Annotated[date | None, Query()] = None,
        key_id: Annotated[list[str] | None, Query(max_length=100)] = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    ) -> dict[str, Any]:
        """The sessions (an agent's runs, a chat) seen on one day, newest first."""
        day = day or utcnow().date()
        try:
            rows = await gateway.store.sessions_summary(day, key_id, limit)
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        return {"day": day.isoformat(), "data": rows}

    @router.get("/ledger/sessions/{session}")
    async def ledger_session(session: str, actor: Actor) -> dict[str, Any]:
        """One session in full: its totals, and the same for each task and model in it."""
        if not _SESSION.match(session):
            raise HTTPException(404, "no such session")
        try:
            detail = await gateway.store.session_detail(session)
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        if detail is None:
            raise HTTPException(404, "no such session")
        return detail

    @router.get("/samples")
    async def samples(
        actor: Actor,
        key_id: Annotated[str | None, Query()] = None,
        task: Annotated[str | None, Query(max_length=64)] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
    ) -> dict[str, Any]:
        """Kept content, newest first, for building evaluation sets. Redacted when kept."""
        try:
            rows = await gateway.store.list_samples(key_id, task, limit)
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        return {"data": rows}

    @router.delete("/samples")
    async def delete_samples(
        actor: Actor, key_id: Annotated[str, Query(min_length=1)]
    ) -> dict[str, Any]:
        """Delete everything kept for one key, at once. The audit log records it."""
        if not _KEY_ID.match(key_id):
            raise HTTPException(404, "no such key")
        try:
            deleted = await gateway.store.delete_samples(key_id, actor)
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        return {"key_id": key_id, "deleted": deleted}

    @router.post("/flush")
    async def flush(actor: Actor) -> dict[str, Any]:
        """Write queued ledger records and request logs now, rather than on the timer."""
        try:
            written = await gateway.ledger.flush()
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        files = await gateway.request_log.flush()
        return {"ledger_records_written": written, "request_log_files": len(files)}

    def _canary(route: str) -> dict[str, Any]:
        for entry in gateway.canaries.status():
            if entry["route"] == route:
                return entry
        raise HTTPException(404, f"route {route!r} has no canary")

    @router.get("/canaries")
    async def canaries(actor: Actor) -> dict[str, Any]:
        """Each canary: its policy and share, whether it runs, and how each arm has done lately."""
        return {"data": gateway.canaries.status()}

    @router.post("/canaries/{route}/pause")
    async def pause_canary(route: str, actor: Actor) -> dict[str, Any]:
        """Send all of the route's traffic by its own targets again. This takes effect even when
        the audit log cannot be written, since stopping a canary must never wait on it."""
        _canary(route)
        gateway.canaries.pause(route, f"paused by {actor}")
        gateway.metrics.canary_active.labels(route).set(0)
        audited = True
        try:
            await gateway.store.append_audit(actor, "canary.pause", route, {})
        except StoreUnavailable:
            audited = False
        return {**_canary(route), "audited": audited}

    @router.post("/canaries/{route}/resume")
    async def resume_canary(route: str, actor: Actor) -> dict[str, Any]:
        """Run the canary again, judged afresh. Written to the audit log first."""
        before = _canary(route)
        try:
            await gateway.store.append_audit(
                actor, "canary.resume", route, {"reason": before["reason"]}
            )
        except StoreUnavailable as exc:
            raise _unavailable(exc) from None
        gateway.canaries.resume(route)
        gateway.metrics.canary_active.labels(route).set(1)
        return _canary(route)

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
