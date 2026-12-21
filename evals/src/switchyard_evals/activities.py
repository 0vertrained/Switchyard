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
from .client import Batches, Gateway, ModelError, Models
from .report import summarize, write_results
from .shapes import (
    MAX_ATTEMPTS,
    Answered,
    Collected,
    Finish,
    ItemCall,
    JudgeBatch,
    JudgeBatchCall,
    JudgeCall,
    Judged,
    JudgingSent,
)
from .suites import Suite, load_suite

# Swapped in tests for a fake. A worker makes one client and keeps it.
models_factory: Callable[[], Models] = Gateway
_models: Models | None = None
_suites: dict[tuple[str, float], Suite] = {}
HEARTBEAT_EVERY = 5.0
# The model name for the answers a suite already holds: graded, never asked for again.
RECORDED = "recorded"
# The longest answer a model may give, as long as Ensemble's own requests allow through the
# gateway (its Anthropic providers' max_output_tokens). An answer cut shorter would be graded
# as worse than it is, and a model that thinks first could run out before answering at all.
ANSWER_MAX_TOKENS = 32_000
TOOL_CALLS_ONLY = "replied only by asking to call tools"
# Each batch's body stays well under the gateway's limit, 32 MB by default.
BATCH_BYTES = 12_000_000
BATCH_REQUESTS = 2_000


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
        # A replay's empty answer is what the model said, nothing, and is judged as such, as
        # its caller would have received it. A sampled item with no answer has none to judge.
        ok = bool(item.answer) or bool(item.answered_by)
        _write(
            path,
            {
                "ok": ok,
                "error": "" if ok else "the item has no recorded answer",
                "text": item.answer,
                "cost_usd": 0.0,
                "provider": "recorded",
                # A replayed suite's answers came from a model in an earlier run; a sampled
                # suite's, from production.
                "answered_by": item.answered_by or "recorded",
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
                max_tokens=ANSWER_MAX_TOKENS,
            )
        )
    except ModelError as err:
        if err.retryable and activity.info().attempt < MAX_ATTEMPTS:
            raise  # Temporal asks again, with backoff
        record = {"ok": False, "error": str(err), "cost_usd": 0.0}
        _write(path, record)
        return Answered(call.item_id, call.model, False, 0.0, str(err))
    if not reply.text.strip() and reply.tool_calls:
        # An agent's next step, not an answer: a reply that only asks to call tools needs the
        # tools run and the conversation carried on, which a single reply cannot show. It is
        # counted apart, as the samples leave out production replies that were only tool calls,
        # rather than graded as an empty answer.
        error = f"{TOOL_CALLS_ONLY} ({', '.join(reply.tool_calls)})"
        _write(
            path,
            {
                "ok": False,
                "error": error,
                "cost_usd": reply.cost_usd,
                "input_tokens": reply.input_tokens,
                "output_tokens": reply.output_tokens,
                "latency_ms": reply.latency_ms,
            },
        )
        return Answered(call.item_id, call.model, False, reply.cost_usd, error)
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


def _batches_client() -> Batches:
    client = _models_client()
    if not hasattr(client, "submit_batch"):
        raise RuntimeError("this models client cannot send batches")
    return client  # type: ignore[return-value]


def _judgment_failed(
    run_id: str, model: str, item_id: str, error: str, cost: float = 0.0
) -> Judged:
    record = {"ok": False, "score": 0, "reason": "", "cost_usd": cost, "error": error}
    _write(judgment_path(run_id, model, item_id), record)
    return Judged(item_id, model, False, 0, cost, error)


def _chunks(work: list[Any]) -> list[list[Any]]:
    """Work split into batches no bigger than the gateway takes."""
    chunks: list[list[Any]] = [[]]
    size = 0
    for entry in work:
        weight = len(json.dumps(entry[2])) + 200
        if chunks[-1] and (size + weight > BATCH_BYTES or len(chunks[-1]) >= BATCH_REQUESTS):
            chunks.append([])
            size = 0
        chunks[-1].append(entry)
        size += weight
    return [chunk for chunk in chunks if chunk]


@activity.defn
async def submit_judging(call: JudgeBatchCall) -> JudgingSent:
    """Send a run's judgments as batches. A judgment kept from an earlier try is not sent
    again, and a retry of this activity gets back the batches the last try sent, by their
    idempotency keys, instead of paying for them twice. A batch is sent only if its worst
    case fits in what is left under the run's cap."""
    items = _suite(call.suite_path).by_id()
    judged: list[Judged] = []
    pending: list[tuple[str, str, list[dict[str, str]]]] = []
    for item_id, model in call.pairs:
        kept = _read(judgment_path(call.run_id, model, item_id))
        if kept is not None and kept["ok"]:
            judged.append(Judged(item_id, model, True, kept["score"], kept["cost_usd"]))
            continue
        answer = _read(answer_path(call.run_id, model, item_id))
        if not answer or not answer["ok"]:
            judged.append(Judged(item_id, model, False, error="no answer to judge"))
            continue
        item = items[item_id]
        messages = graders.judge_messages(item.messages, item.reference, answer["text"])
        pending.append((item_id, model, messages))
    chunks = _chunks(pending)
    # Tied to this execution of the workflow: a retried activity finds its batches again,
    # while a later rerun of the run sends new ones for whatever is still unjudged.
    execution = activity.info().workflow_run_id
    client = _batches_client()
    batches: list[JudgeBatch] = []
    errors: list[str] = []
    room = call.room_usd
    for number, chunk in enumerate(chunks):
        named = [(f"j{i}", item_id, model, msgs) for i, (item_id, model, msgs) in enumerate(chunk)]
        name = hashlib.sha256(f"{execution}:{call.judge_model}:{number}".encode()).hexdigest()
        reason = "not sent: the run's cap is used up" if room <= 0 else ""
        if not reason:
            try:
                state = await _beating(
                    client.submit_batch(
                        call.judge_model,
                        [(cid, msgs) for cid, _, _, msgs in named],
                        task="eval.judge",
                        session=f"eval:{call.run_id}",
                        idempotency_key=f"judge-{name[:40]}",
                        max_cost_usd=round(room, 6),
                    )
                )
            except ModelError as err:
                if err.retryable and activity.info().attempt < MAX_ATTEMPTS:
                    raise
                reason = str(err)
                if "max_cost_usd" in reason:
                    reason += "; that is what is left under the run's cap, so raise --cap"
        if reason:
            errors.append(f"batch {number + 1} of {len(chunks)} ({len(chunk)} judgments): {reason}")
            judged.extend(_judgment_failed(call.run_id, m, i, reason) for _, i, m, _ in named)
            continue
        room -= state.estimate_usd
        batches.append(
            JudgeBatch(
                call.run_id,
                call.suite_path,
                call.judge_model,
                state.batch_id,
                [[cid, item_id, model] for cid, item_id, model, _ in named],
                state.estimate_usd,
            )
        )
    return JudgingSent(batches, judged, errors)


@activity.defn
async def collect_judging(batch: JudgeBatch) -> Collected:
    """Once a batch has ended, write its judgments to the run's folder, then delete it at
    the gateway so the provider no longer holds the prompts and answers."""
    client = _batches_client()
    state = await _beating(client.batch(batch.batch_id))
    if state.status in ("submitted", "in_progress"):
        return Collected(False)
    if state.status == "deleted":
        # An earlier try saved the judgments, then deleted the batch.
        judged = []
        for _, item_id, model in batch.items:
            kept = _read(judgment_path(batch.run_id, model, item_id))
            if kept is None:
                judged.append(Judged(item_id, model, False, error="the batch was deleted"))
            else:
                judged.append(
                    Judged(
                        item_id, model, kept["ok"], kept["score"], kept["cost_usd"], kept["error"]
                    )
                )
        return Collected(True, judged)
    replies = {reply.custom_id: reply for reply in state.replies}
    judged = []
    for custom_id, item_id, model in batch.items:
        reply = replies.get(custom_id)
        if reply is None or not reply.ok:
            error = f"batch: {reply.error if reply else 'no result for this judgment'}"
            cost = reply.cost_usd if reply else 0.0
            judged.append(_judgment_failed(batch.run_id, model, item_id, error, cost))
            continue
        try:
            judgment = graders.parse_judgment(reply.text)
        except ValueError as err:
            judged.append(_judgment_failed(batch.run_id, model, item_id, str(err), reply.cost_usd))
            continue
        _write(
            judgment_path(batch.run_id, model, item_id),
            {
                "ok": True,
                "score": judgment.score,
                "reason": judgment.reason,
                "cost_usd": reply.cost_usd,
                "error": "",
                "batch_id": batch.batch_id,
            },
        )
        judged.append(Judged(item_id, model, True, judgment.score, reply.cost_usd))
    try:
        await client.delete_batch(batch.batch_id)
    except ModelError as err:
        activity.logger.warning("could not delete batch %s: %s", batch.batch_id, err)
    return Collected(True, judged)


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
    elif answered and grader != "none":
        score = graders.SCORERS[grader](text, item.reference)
    if grader == "judge":
        passed = judge_score is not None and judge_score >= graders.PASS_SCORE
    elif grader == "none":
        passed = None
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
