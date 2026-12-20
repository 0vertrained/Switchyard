"""The work of a run: asking each model, judging, and writing the results.

Every answer and judgment is written to the run's folder as soon as it is paid for, and read
back instead of asked again. Temporal already does not repeat an activity whose result it has
recorded; the folder covers the gap where a call was paid for and the worker died before
Temporal heard back.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from temporalio import activity

from . import graders
from .client import Gateway, ModelError, Models
from .report import summarize, write_results
from .shapes import MAX_ATTEMPTS, Answered, Finish, ItemCall, JudgeCall, Judged
from .suites import Suite, load_suite

# Swapped in tests for a fake. A worker makes one client and keeps it.
models_factory: Callable[[], Models] = Gateway
_models: Models | None = None
_suites: dict[tuple[str, float], Suite] = {}
HEARTBEAT_EVERY = 5.0
# The model name for the answers a suite already holds: graded, never asked for again.
RECORDED = "recorded"


def results_root() -> Path:
    return Path(os.environ.get("SWITCHYARD_EVALS_RESULTS", "data/evals"))


def run_dir(run_id: str) -> Path:
    return results_root() / run_id


def _models_client() -> Models:
    global _models
    if _models is None:
        _models = models_factory()
    return _models


def reset_models() -> None:
    global _models
    _models = None


def _suite(path: str) -> Suite:
    key = (path, Path(path).stat().st_mtime)
    if key not in _suites:
        _suites[key] = load_suite(path)
    return _suites[key]


def _slug(text: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", text)[:60]
    return f"{safe}-{hashlib.sha256(text.encode()).hexdigest()[:8]}"


def answer_path(run_id: str, model: str, item_id: str) -> Path:
    return run_dir(run_id) / "answers" / _slug(model) / f"{_slug(item_id)}.json"


def judgment_path(run_id: str, model: str, item_id: str) -> Path:
    return run_dir(run_id) / "judgments" / _slug(model) / f"{_slug(item_id)}.json"


def _write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(data))
    partial.replace(path)  # atomic: a reader sees all of it or none


def _read(path: Path) -> dict[str, Any] | None:
    return json.loads(path.read_text()) if path.exists() else None


async def _beating(call: Any) -> Any:
    """Await a model call, telling Temporal every few seconds that this worker is alive. A
    worker that dies stops beating, and its calls move to another worker within a minute
    rather than when their 15-minute timeout runs out."""
    task = asyncio.ensure_future(call)
    while True:
        done, _ = await asyncio.wait({task}, timeout=HEARTBEAT_EVERY)
        if done:
            return task.result()
        activity.heartbeat()


def _suite_task(path: str, item_task: str) -> str:
    return item_task or f"eval.{Path(path).stem}"


@activity.defn
async def answer_item(call: ItemCall) -> Answered:
    path = answer_path(call.run_id, call.model, call.item_id)
    kept = _read(path)
    if kept is not None:
        return Answered(call.item_id, call.model, kept["ok"], kept["cost_usd"], kept["error"], True)
    item = _suite(call.suite_path).by_id()[call.item_id]
    if call.model == RECORDED:
        ok = bool(item.answer)
        _write(
            path,
            {
                "ok": ok,
                "error": "" if ok else "the item has no recorded answer",
                "text": item.answer,
                "cost_usd": 0.0,
                "provider": "recorded",
                "answered_by": "recorded",
            },
        )
        return Answered(call.item_id, call.model, ok, 0.0, "" if ok else "no recorded answer")
    try:
        reply = await _beating(
            _models_client().complete(
                call.model,
                item.messages,
                task=_suite_task(call.suite_path, item.task),
                session=f"eval:{call.run_id}",
            )
        )
    except ModelError as err:
        if err.retryable and activity.info().attempt < MAX_ATTEMPTS:
            raise  # Temporal asks again, with backoff
        record = {"ok": False, "error": str(err), "cost_usd": 0.0}
        _write(path, record)
        return Answered(call.item_id, call.model, False, 0.0, str(err))
    _write(
        path,
        {
            "ok": True,
            "error": "",
            "text": reply.text,
            "cost_usd": reply.cost_usd,
            "input_tokens": reply.input_tokens,
            "output_tokens": reply.output_tokens,
            "latency_ms": reply.latency_ms,
            "provider": reply.provider,
            "answered_by": reply.model,
        },
    )
    return Answered(call.item_id, call.model, True, reply.cost_usd)


@activity.defn
async def judge_item(call: JudgeCall) -> Judged:
    path = judgment_path(call.run_id, call.model, call.item_id)
    kept = _read(path)
    # A judgment that failed (a spent budget, an outage) is tried again when the run is; only a
    # judgment that got a score is kept for good.
    if kept is not None and kept["ok"]:
        return Judged(
            call.item_id, call.model, kept["ok"], kept["score"], kept["cost_usd"], kept["error"]
        )
    answer = _read(answer_path(call.run_id, call.model, call.item_id))
    if not answer or not answer["ok"]:
        return Judged(call.item_id, call.model, False, error="no answer to judge")
    item = _suite(call.suite_path).by_id()[call.item_id]
    try:
        reply = await _beating(
            _models_client().complete(
                call.judge_model,
                graders.judge_messages(item.messages, item.reference, answer["text"]),
                task="eval.judge",
                session=f"eval:{call.run_id}",
            )
        )
    except ModelError as err:
        if err.retryable and activity.info().attempt < MAX_ATTEMPTS:
            raise
        _write(path, {"ok": False, "score": 0, "reason": "", "cost_usd": 0.0, "error": str(err)})
        return Judged(call.item_id, call.model, False, error=str(err))
    try:
        judgment = graders.parse_judgment(reply.text)
    except ValueError as err:
        record = {"ok": False, "score": 0, "reason": "", "cost_usd": reply.cost_usd}
        _write(path, {**record, "error": str(err)})
        return Judged(call.item_id, call.model, False, 0, reply.cost_usd, str(err))
    _write(
        path,
        {
            "ok": True,
            "score": judgment.score,
            "reason": judgment.reason,
            "cost_usd": reply.cost_usd,
            "error": "",
        },
    )
    return Judged(call.item_id, call.model, True, judgment.score, reply.cost_usd)


@activity.defn
async def list_items(suite_path: str) -> list[str]:
    return [item.id for item in _suite(suite_path).items]


@activity.defn
async def finish(done: Finish) -> dict[str, Any]:
    """Grade what was answered, write results.parquet and summary.json, return the summary."""
    spec = done.spec
    suite = _suite(spec.suite_path)
    rows: list[dict[str, Any]] = []
    for item in suite.items:
        for model in spec.models:
            answer = _read(answer_path(spec.run_id, model, item.id))
            judgment = _read(judgment_path(spec.run_id, model, item.id))
            rows.append(_row(spec.run_id, suite.name, spec.grader, item, model, answer, judgment))
    out = run_dir(spec.run_id)
    write_results(rows, out / "results.parquet")
    summary = summarize(rows, spec, done)
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def _row(
    run_id: str,
    suite: str,
    grader: str,
    item: Any,
    model: str,
    answer: dict[str, Any] | None,
    judgment: dict[str, Any] | None,
) -> dict[str, Any]:
    answered = bool(answer and answer["ok"])
    text = answer.get("text", "") if answer else ""
    score: float | None = None
    judge_score = None
    if answered and grader == "judge":
        if judgment and judgment["ok"]:
            judge_score = int(judgment["score"])
            score = (judge_score - 1) / 4
    elif answered:
        score = graders.SCORERS[grader](text, item.reference)
    if grader == "judge":
        passed = judge_score is not None and judge_score >= graders.PASS_SCORE
    else:
        passed = score is not None and score >= 1.0
    return {
        "run_id": run_id,
        "suite": suite,
        "item_id": item.id,
        "model": model,
        "status": "answered" if answered else ("failed" if answer else "not_run"),
        "answer": text,
        "reference": item.reference,
        "grader": grader,
        "score": score,
        "passed": passed,
        "judge_score": judge_score,
        "judge_reason": (judgment or {}).get("reason", ""),
        "cost_usd": float((answer or {}).get("cost_usd", 0.0)),
        "judge_cost_usd": float((judgment or {}).get("cost_usd", 0.0)),
        "input_tokens": int((answer or {}).get("input_tokens", 0)),
        "output_tokens": int((answer or {}).get("output_tokens", 0)),
        "latency_ms": (answer or {}).get("latency_ms"),
        "answered_by": (answer or {}).get("answered_by", ""),
        "error": (answer or {}).get("error", ""),
        "judge_error": (judgment or {}).get("error", "") if answered and grader == "judge" else "",
    }
