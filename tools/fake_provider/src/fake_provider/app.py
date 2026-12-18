"""A fake model provider that speaks the OpenAI chat completions API.

It answers instantly by default and can be told to misbehave through POST /control:
fail with a given status, fail a share of requests at random, hang, answer slowly, cut
streams off part way, or stop reporting token usage. GET /usage reports what it would
have billed, which is how the drills check the gateway's ledger.

Token counts are words, not real tokens. That is fine here: the gateway trusts whatever
usage a provider reports, so what matters is that both sides count the same requests.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator
from typing import Any, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

_FILLER = (
    "switchyard routes each request to the model it needs and keeps the bill honest "
    "while the fake provider stands in for the real ones during drills"
).split()


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["ok", "echo", "error", "hang"] = "ok"
    error_status: int = Field(default=503, ge=400, le=599)
    error_rate: float = Field(default=0.0, ge=0, le=1)
    latency_ms: float = Field(default=0.0, ge=0)
    token_delay_ms: float = Field(default=0.0, ge=0)
    output_tokens: int = Field(default=16, ge=1, le=4096)
    report_usage: bool = True
    drop_stream_after: int | None = Field(default=None, ge=0)


class ControlPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["ok", "echo", "error", "hang"] | None = None
    error_status: int | None = Field(default=None, ge=400, le=599)
    error_rate: float | None = Field(default=None, ge=0, le=1)
    latency_ms: float | None = Field(default=None, ge=0)
    token_delay_ms: float | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=1, le=4096)
    report_usage: bool | None = None
    drop_stream_after: int | None = Field(default=None, ge=0)
    reset: bool = False


def _words(messages: list[dict[str, Any]]) -> list[str]:
    words: list[str] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            words.extend(content.split())
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    words.extend(part["text"].split())
    return words


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        if message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


class Usage:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.requests = 0
        self.errors = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.by_model: dict[str, dict[str, int]] = defaultdict(
            lambda: {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0}
        )

    def add(self, model: str, prompt: int, completion: int) -> None:
        self.requests += 1
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        row = self.by_model[model]
        row["requests"] += 1
        row["prompt_tokens"] += prompt
        row["completion_tokens"] += completion

    def view(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "errors": self.errors,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "by_model": dict(self.by_model),
        }


def create_app(name: str | None = None) -> FastAPI:
    name = name or os.environ.get("FAKE_PROVIDER_NAME", "fake")
    required_key = os.environ.get("FAKE_PROVIDER_API_KEY")
    app = FastAPI(title=f"Fake provider ({name})", docs_url=None, redoc_url=None)
    state = {"control": Control(), "usage": Usage()}

    def control() -> Control:
        return state["control"]  # type: ignore[return-value]

    def usage() -> Usage:
        return state["usage"]  # type: ignore[return-value]

    def error(status: int, message: str) -> JSONResponse:
        usage().errors += 1
        return JSONResponse(
            {"error": {"message": message, "type": "fake_error", "code": str(status)}},
            status_code=status,
        )

    @app.post("/v1/chat/completions", response_model=None)
    async def completions(request: Request) -> Response:
        if required_key:
            auth = request.headers.get("authorization", "")
            if auth != f"Bearer {required_key}":
                return error(401, "invalid api key")
        try:
            body = await request.json()
        except ValueError:
            return error(400, "invalid JSON")
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return error(400, "messages must be a non-empty list")
        model = str(body.get("model", "fake-model"))
        ctl = control()
        if ctl.latency_ms:
            await asyncio.sleep(ctl.latency_ms / 1000)
        if ctl.mode == "hang":
            await asyncio.sleep(3600)
        if ctl.mode == "error" or (ctl.error_rate and random.random() < ctl.error_rate):  # noqa: S311
            return error(ctl.error_status, f"{name} is failing on purpose")

        prompt_tokens = len(_words(messages))
        if ctl.mode == "echo":
            output = _last_user_text(messages).split() or ["(empty)"]
        else:
            output = [_FILLER[i % len(_FILLER)] for i in range(ctl.output_tokens)]
        completion_id = f"chatcmpl-{uuid.uuid4().hex}"
        created = int(time.time())

        if not body.get("stream"):
            usage().add(model, prompt_tokens, len(output))
            payload: dict[str, Any] = {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": " ".join(output)},
                        "finish_reason": "stop",
                    }
                ],
            }
            if ctl.report_usage:
                payload["usage"] = {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": len(output),
                    "total_tokens": prompt_tokens + len(output),
                }
            return JSONResponse(payload)

        options = body.get("stream_options") or {}
        include_usage = bool(options.get("include_usage")) and ctl.report_usage
        drop_after = ctl.drop_stream_after
        delay = ctl.token_delay_ms / 1000

        def chunk(delta: dict[str, Any], finish: str | None = None) -> bytes:
            data = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            return f"data: {json.dumps(data)}\n\n".encode()

        async def stream() -> AsyncIterator[bytes]:
            sent = 0
            try:
                yield chunk({"role": "assistant", "content": ""})
                for i, word in enumerate(output):
                    if drop_after is not None and i >= drop_after:
                        return
                    if delay:
                        await asyncio.sleep(delay)
                    yield chunk({"content": word if i == 0 else f" {word}"})
                    sent += 1
                yield chunk({}, finish="stop")
                if include_usage:
                    data = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [],
                        "usage": {
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": len(output),
                            "total_tokens": prompt_tokens + len(output),
                        },
                    }
                    yield f"data: {json.dumps(data)}\n\n".encode()
                yield b"data: [DONE]\n\n"
            finally:
                # Bill what was generated, as a real provider would, even if cut short.
                usage().add(model, prompt_tokens, sent)

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        return {"object": "list", "data": [{"id": "fake-small", "object": "model"}]}

    @app.get("/control")
    async def get_control() -> dict[str, Any]:
        return control().model_dump()

    @app.post("/control")
    async def set_control(patch: ControlPatch) -> dict[str, Any]:
        base = Control() if patch.reset else control()
        changes = patch.model_dump(exclude_unset=True, exclude={"reset"})
        state["control"] = base.model_copy(update=changes)
        return control().model_dump()

    @app.get("/usage")
    async def get_usage() -> dict[str, Any]:
        return usage().view()

    @app.post("/usage/reset")
    async def reset_usage() -> dict[str, Any]:
        usage().reset()
        return usage().view()

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "name": name}

    return app


def main() -> None:
    import uvicorn

    uvicorn.run(
        create_app(),
        host=os.environ.get("FAKE_PROVIDER_HOST", "0.0.0.0"),  # noqa: S104 - container
        port=int(os.environ.get("FAKE_PROVIDER_PORT", "9000")),
        access_log=False,
    )


if __name__ == "__main__":
    main()
