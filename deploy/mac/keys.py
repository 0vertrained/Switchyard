"""Ensemble's key, and a check of the way to Ollama. setup.sh runs this in the gateway's container:

    python - check        send one short request through the gateway, with a key made for it
                          and revoked after
    python - key          make Ensemble's key if it has none, and print it, once
    python - key --new    revoke Ensemble's key and make another
    python - status       Ensemble's key, and the calls made with it since yesterday (UTC)
    python - evals-key M [--new]  let the eval engine's key call models M (a,b,c); with --new, or
                          when it has none, revoke it and make another, with the old one's budget
    python - evals-budget [D]  the eval engine's daily budget, set to D dollars when given
    python - samples [N]  the newest N (default 200) samples of Ensemble's calls, as a suite:
                          one JSON line each, with the answer Ensemble got as "answer"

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
from datetime import UTC, datetime, timedelta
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


def ago(when: str) -> str:
    seconds = (datetime.now(UTC) - datetime.fromisoformat(when)).total_seconds()
    if seconds < 90:
        return "just now"
    if seconds < 90 * 60:
        return f"{round(seconds / 60)} minutes ago"
    return f"{round(seconds / 3600)} hours ago"


def status() -> list[str]:
    """Lines for check.sh: ok, FIX or note, then what was found."""
    status, listing, _ = call("GET", "/admin/keys")
    if status != 200:
        return [f"FIX   Switchyard's admin API answered HTTP {status}: {said(listing)}"]
    live = [k for k in listing["data"] if k["name"] == NAME and k["revoked_at"] is None]
    if not live:
        return ["FIX   Ensemble has no key. Run setup.sh again to make one."]
    key_id = live[0]["key_id"]
    lines = [f"ok    Ensemble's key is live ({key_id}, made {live[0]['created_at'][:10]})."]

    # Ledger writes are batched, so the newest calls are written before they are read.
    call("POST", "/admin/flush")
    today = datetime.now(UTC).date()
    sessions: list[dict[str, Any]] = []
    tasks: dict[str, int] = {}
    for day in (today - timedelta(days=1), today):
        _, got, _ = call("GET", f"/admin/ledger/sessions?day={day}&key_id={key_id}&limit=1000")
        sessions.extend(got["data"])
        _, got, _ = call("GET", f"/admin/ledger/tasks?day={day}&key_id={key_id}")
        for row in got["data"]:
            tasks[row["task"]] = tasks.get(row["task"], 0) + row["requests"]
    if not sessions:
        return [*lines, "none  Ensemble has made no calls with it since yesterday (UTC)."]

    total = {
        name: sum(row[name] for row in sessions)
        for name in ("requests", "errors", "fell_back", "input_tokens", "output_tokens", "cost_usd")
    }
    mark = "ok   " if total["errors"] < total["requests"] else "FIX  "
    lines.append(
        f"{mark} {total['requests']} calls from Ensemble since yesterday (UTC), "
        f"{total['errors']} of them failed and {total['fell_back']} fell back: "
        f"{total['input_tokens']:,} tokens in, {total['output_tokens']:,} out, "
        f"${total['cost_usd']:.4f}."
    )
    for row in sorted(sessions, key=lambda row: row["last_at"], reverse=True)[:5]:
        lines.append(
            f"        {row['session']}: {row['requests']} calls, the last {ago(row['last_at'])}"
        )
    if len(sessions) > 5:
        lines.append(f"        and {len(sessions) - 5} more sessions")
    named = ", ".join(f"{task} {count}" for task, count in sorted(tasks.items()))
    lines.append(f"        by role and artifact: {named}")
    return lines


EVALS_BUDGET = 5.0


def evals_key(models: list[str], new: bool = False) -> str:
    """The eval engine's key: only the models it compares, at most $5 a day unless raised, and
    no samples, since eval traffic is the suite's own text. More models are let in on the same
    key, which keeps its budget and what it spent today: a key made again would start the day
    at nothing spent. A new key (--new, for a .env that lost its key) keeps the old budget."""
    status, listing, _ = call("GET", "/admin/keys")
    if status != 200:
        return f"fail HTTP {status}: {said(listing)}"
    live = [k for k in listing["data"] if k["name"] == "evals" and k["revoked_at"] is None]
    if live and not new:
        key_id = live[0]["key_id"]
        status, got, _ = call("PATCH", f"/admin/keys/{key_id}", {"allowed_models": models})
        if status != 200:
            return f"fail HTTP {status}: {said(got)}"
        return f"models {','.join(got['key']['allowed_models'])}"
    budget = EVALS_BUDGET
    for old in live:
        budget = old.get("daily_budget_usd") or budget
        call("POST", f"/admin/keys/{old['key_id']}/revoke")
    status, made, _ = call(
        "POST",
        "/admin/keys",
        {"name": "evals", "team": "evals", "allowed_models": models, "daily_budget_usd": budget},
    )
    if status != 201:
        return f"fail HTTP {status}: {said(made)}"
    return f"key {made['api_key']}"


def evals_budget(dollars: float | None) -> str:
    """The eval engine's daily budget, and what it spent today (UTC); set first when given."""
    status, listing, _ = call("GET", "/admin/keys")
    if status != 200:
        return f"fail HTTP {status}: {said(listing)}"
    live = [k for k in listing["data"] if k["name"] == "evals" and k["revoked_at"] is None]
    if not live:
        return "fail the eval engine has no key yet: run any evals.sh command that runs a suite"
    key_id, was = live[0]["key_id"], live[0].get("daily_budget_usd")
    if dollars is not None:
        if not 0 < dollars <= 200:
            return "fail a daily budget is more than $0 and at most $200"
        status, got, _ = call("PATCH", f"/admin/keys/{key_id}", {"daily_budget_usd": dollars})
        if status != 200:
            return f"fail HTTP {status}: {said(got)}"

    def dollars_of(value: float | None) -> str:
        return "no limit" if value is None else f"${value:.2f} a day"

    status, summary, _ = call("GET", f"/admin/ledger/summary?key_id={key_id}")
    spent = (
        f"; ${summary['totals']['cost_usd']:.2f} spent today (UTC)"
        if status == 200
        else f"; today's spend unknown (HTTP {status})"
    )
    if dollars is None:
        return f"budget {dollars_of(was)}{spent}"
    return f"budget {dollars_of(dollars)} (was {dollars_of(was)}){spent}"


def as_text(content: object) -> str:
    """A message's content as plain text, whatever shape the client sent it in."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in content
        )
    return "" if content is None else json.dumps(content)


def as_suite_line(sample: dict[str, Any]) -> str | None:
    """One sample as a suite item, or None when it cannot be graded whole."""
    if sample["truncated"] or not sample["response"].strip():
        return None  # cut short when kept, or an answer that was only tool calls
    messages = []
    for message in json.loads(sample["messages"]):
        text = as_text(message.get("content"))
        if message.get("tool_calls"):
            text = (text + "\n" + json.dumps(message["tool_calls"])).strip()
        messages.append({"role": str(message.get("role", "user")), "content": text})
    return json.dumps(
        {
            "id": sample["request_id"],
            "task": sample["task"],
            "messages": messages,
            "answer": sample["response"],
            "session": sample["session"],
            "model": sample["model"],
            "ts": sample["ts"],
        },
        ensure_ascii=False,
    )


def samples(limit: int) -> list[str]:
    """Ensemble's kept samples as suite lines, newest first. Says on stderr what it skipped."""
    status, listing, _ = call("GET", "/admin/keys")
    if status != 200:
        return [json.dumps({"error": f"HTTP {status}: {said(listing)}"})]
    kept: list[dict[str, Any]] = []
    for key_id in sorted(k["key_id"] for k in listing["data"] if k["name"] == NAME):
        status, got, _ = call("GET", f"/admin/samples?key_id={key_id}&limit={limit}")
        if status != 200:
            return [json.dumps({"error": f"HTTP {status}: {said(got)}"})]
        kept.extend(got["data"])
    kept.sort(key=lambda sample: sample["ts"], reverse=True)
    lines = [line for line in map(as_suite_line, kept[:limit]) if line]
    if skipped := min(len(kept), limit) - len(lines):
        print(f"Skipped {skipped}: cut short when kept, or only tool calls.", file=sys.stderr)
    return lines


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action == "check":
        print(check())
    elif action == "key":
        print(key(new="--new" in sys.argv[2:]))
    elif action == "status":
        print("\n".join(status()))
    elif action == "samples":
        print("\n".join(samples(int(sys.argv[2]) if len(sys.argv) > 2 else 200)))
    elif action == "evals-key":
        models = [m for m in (sys.argv[2] if len(sys.argv) > 2 else "").split(",") if m]
        print(evals_key(models, new="--new" in sys.argv[3:]))
    elif action == "evals-budget":
        try:
            dollars = float(sys.argv[2]) if len(sys.argv) > 2 else None
        except ValueError:
            dollars = -1.0
        print(evals_budget(dollars))
    else:
        print(f"fail unknown action {action!r}")
