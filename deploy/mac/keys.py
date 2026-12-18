"""Ensemble's key, and a check of the way to Ollama. setup.sh runs this in the gateway's container:

    python - check        send one short request through the gateway, with a key made for it
                          and revoked after
    python - key          make Ensemble's key if it has none, and print it, once
    python - key --new    revoke Ensemble's key and make another

The admin token is the container's own SWITCHYARD_ADMIN_TOKEN, so it is never on a command line.
Each action prints one line for setup.sh: a word for what happened, then the detail.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any

BASE = os.environ.get("SWITCHYARD_ADMIN_URL", "http://127.0.0.1:8080")
ROUTE = os.environ.get("SWITCHYARD_ENSEMBLE_ROUTE", "ensemble")
NAME = "ensemble-server"


def call(
    method: str,
    path: str,
    body: object = None,
    *,
    token: str | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, Any, Any]:
    # BASE is the gateway's own http address, never a value from outside.
    request = urllib.request.Request(  # noqa: S310
        BASE + path,
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={
            "Authorization": f"Bearer {token or os.environ['SWITCHYARD_ADMIN_TOKEN']}",
            "Content-Type": "application/json",
            **(headers or {}),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return response.status, json.loads(response.read() or b"null"), response.headers
    except urllib.error.HTTPError as error:
        text = error.read().decode(errors="replace")
        try:
            detail = json.loads(text)
        except ValueError:
            detail = text
        return error.code, detail, error.headers
    except (urllib.error.URLError, TimeoutError) as error:
        return 0, str(error), {}


def said(detail: Any) -> str:
    """What an error answer says, on one line."""
    if isinstance(detail, dict):
        error = detail.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        if detail.get("detail"):
            return str(detail["detail"])
    return " ".join(str(detail).split())[:400]


def check() -> str:
    status, made, _ = call(
        "POST",
        "/admin/keys",
        {
            "name": "setup-check",
            "team": "setup",
            "allowed_models": [ROUTE],
            "daily_budget_usd": 0.05,
        },
    )
    if status != 201:
        return f"fail Switchyard would not make a key for the check (HTTP {status}): {said(made)}"
    try:
        started = time.monotonic()
        status, reply, headers = call(
            "POST",
            "/v1/chat/completions",
            {
                "model": ROUTE,
                "messages": [{"role": "user", "content": "Reply with the single word OK."}],
                "max_tokens": 64,
            },
            token=made["api_key"],
            headers={"X-Switchyard-Task": "setup.check"},
            timeout=300,
        )
        seconds = time.monotonic() - started
        if status != 200:
            return f"fail HTTP {status}: {said(reply)}"
        usage = reply.get("usage") or {}
        provider = headers.get("X-Switchyard-Provider", "?")
        model = f"{provider}/{headers.get('X-Switchyard-Model', '?')}"
        return (
            f"ok {model} answered in {seconds:.1f} s, "
            f"{usage.get('prompt_tokens', 0)} tokens in and {usage.get('completion_tokens', 0)} out"
        )
    finally:
        call("POST", f"/admin/keys/{made['key']['key_id']}/revoke")


def key(new: bool) -> str:
    status, listing, _ = call("GET", "/admin/keys")
    if status != 200:
        return f"fail HTTP {status}: {said(listing)}"
    live = [k for k in listing["data"] if k["name"] == NAME and k["revoked_at"] is None]
    if live and not new:
        return f"exists {live[0]['key_id']}"
    for old in live:
        call("POST", f"/admin/keys/{old['key_id']}/revoke")
    status, made, _ = call(
        "POST",
        "/admin/keys",
        # Only the route Ensemble uses, at most $5 a day, and a fifth of its calls kept,
        # redacted, for grading.
        {
            "name": NAME,
            "team": "ensemble",
            "allowed_models": [ROUTE],
            "daily_budget_usd": 5,
            "sample_rate": 0.2,
        },
    )
    if status != 201:
        return f"fail HTTP {status}: {said(made)}"
    return f"key {made['api_key']}"


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action == "check":
        print(check())
    elif action == "key":
        print(key(new="--new" in sys.argv[2:]))
    else:
        print(f"fail unknown action {action!r}")
