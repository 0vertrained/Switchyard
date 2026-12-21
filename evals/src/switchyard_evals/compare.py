"""Comparing models on the same prompts, every answer graded by both judges.

    switchyard-evals compare-run SUITE --models a,b [--judges J1,J2] [--batch] [--cap 12]
                                 [--answer-cap 20] [--run-id RUN]
    switchyard-evals compare RUN

A model asked twice gives two different answers, and two judges must grade the very same answer
for their agreement to mean anything. So each model answers the suite once, in a run that grades
nothing. Its answers then become a suite of their own, a replay, whose recorded answers are that
model's, and both judges grade each replay as they would any suite. The panel settles each
answer as it always does: by the judges where they agree, by you where they don't
(`grade REPLAY --disputed`).

The comparison is kept in the answering run's folder, as compare.json. Running it again with the
same --run-id picks up where it stopped, without paying again for answers or judgments already
made, and `compare RUN` reports on it at any point.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import statistics
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
from temporalio.client import Client, WorkflowHandle
from temporalio.exceptions import WorkflowAlreadyStartedError

from .agreement import hand_scores, read_grades
from .graders import PASS_SCORE
from .panel import panel
from .shapes import RunSpec
from .suites import load_suite
from .workflows import EvalRun

RECORDED = "recorded"
JUDGES = ("anthropic/claude-sonnet-5-5", "anthropic/claude-opus-5-5")


def replay_name(suite: str, model: str) -> str:
    """ensemble-20261220 and ollama-cloud/kimi-k2.7-code make ensemble-20261220-kimi-k2.7-code."""
    short = re.sub(r"[^A-Za-z0-9._-]+", "-", model.split("/", 1)[-1]).strip("-")
    return f"{suite}-{short}"


def _run_id(suite: str, stamp: str, what: str) -> str:
    return f"{suite}-{stamp}-{what}"


def plan(
    root: Path, run_id: str, suite_path: str, models: list[str], judges: list[str], batch: bool
) -> dict[str, Any]:
    """The comparison's runs and replays: made the first time, read back after that."""
    path = root / run_id / "compare.json"
    if path.exists():
        kept = json.loads(path.read_text())
        if kept["models"] != models or kept["judges"] != judges:
            raise ValueError(
                f"run {run_id} compares {', '.join(kept['models'])}, judged by "
                f"{' and '.join(kept['judges'])}; start a new comparison to change them"
            )
        return kept
    if len(judges) != 2 or judges[0] == judges[1]:
        raise ValueError("a comparison needs two different judges")
    if RECORDED in models:
        raise ValueError("the recorded answers are compared already; name only models to ask")
    suite = Path(suite_path).stem
    names = {model: replay_name(suite, model) for model in models}
    if len(set(names.values())) != len(names):
        raise ValueError("two of the models would share a replay's name")
    stamp = run_id.removeprefix(f"{suite}-")
    replays = {}
    for model, name in names.items():
        replays[model] = {
            "suite": name,
            "path": str(root / "suites" / f"{name}.jsonl"),
            # Ids that start with the replay's name, so `panel` and `grade --disputed` find
            # these runs by themselves as the replay's newest.
            "judge_runs": {
                judge: _run_id(name, stamp, f"judge{n}") for n, judge in enumerate(judges, start=1)
            },
        }
    meta = {
        "run_id": run_id,
        "suite": suite,
        "suite_path": suite_path,
        "models": models,
        "judges": judges,
        "batch": batch,
        "replays": replays,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(meta, indent=2) + "\n")
    return meta


def write_replay(root: Path, meta: dict[str, Any], model: str) -> tuple[Path, int, int]:
    """A suite of one model's answers from the answering run: the items it answered, with its
    answer as each one's recorded answer. An item it did not answer (a call that failed, or one
    the cap left unmade) is left out, not graded as an empty answer: the report counts it apart.
    An answer that came back empty is kept, and judged as the nothing it is.
    Returns the path, how many it answered, and of how many. A replay another comparison made
    is never overwritten."""
    run_id, replay = meta["run_id"], meta["replays"][model]
    path = Path(replay["path"])
    if path.exists():
        first = path.read_text().split("\n", 1)[0]
        made_by = json.loads(first).get("replayed_from") if first.strip() else None
        if made_by != run_id:
            raise ValueError(
                f"{path.name} holds {model}'s answers from run {made_by} already; move it away "
                "to compare again under a new run"
            )
    rows = pq.read_table(root / run_id / "results.parquet").to_pylist()
    answers = {
        r["item_id"]: r["answer"] for r in rows if r["model"] == model and r["status"] == "answered"
    }
    suite = load_suite(meta["suite_path"])
    lines = [
        json.dumps(
            {
                "id": item.id,
                "messages": item.messages,
                "reference": item.reference,
                "task": item.task,
                "answer": answers.get(item.id, ""),
                "answered_by": model,
                "replayed_from": run_id,
            }
        )
        for item in suite.items
        if item.id in answers
    ]
    if not lines:
        return path, 0, len(suite.items)  # nothing to judge, so no replay
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".partial")
    # Prompts and answers, as a sampled suite holds them: readable by its owner only.
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    partial.replace(path)
    return path, len(answers), len(suite.items)


async def _execute(client: Client, queue: str, spec: RunSpec) -> dict[str, Any]:
    """Run a workflow to its end, or wait on it if it is running already (a comparison picked
    up again while one of its runs is still going)."""
    workflow_id = f"eval-{spec.run_id}"
    handle: WorkflowHandle[Any, Any]
    try:
        handle = await client.start_workflow(
            EvalRun.run, spec, id=workflow_id, task_queue=queue, run_timeout=timedelta(days=3)
        )
    except WorkflowAlreadyStartedError:
        handle = client.get_workflow_handle(workflow_id)
    return await handle.result()


async def compare_run(
    client: Client,
    queue: str,
    root: Path,
    meta: dict[str, Any],
    *,
    cap_usd: float,
    answer_cap_usd: float,
    concurrency: int = 2,
    poll_seconds: float = 60.0,
    say: Callable[[str], None] = print,
) -> dict[str, Any]:
    models = meta["models"]
    say(f"Each model answers {meta['suite']} once, in run {meta['run_id']}.")
    answering = RunSpec(
        meta["run_id"],
        meta["suite_path"],
        models,
        grader="none",
        cap_usd=answer_cap_usd,
        concurrency=concurrency,
    )
    answered = await _execute(client, queue, answering)
    for entry in answered["models"]:
        say(
            f"  {entry['model']}: {entry['answered']} of {entry['items']} answered, "
            f"${entry['cost_usd']:.4f}"
        )
    if answered["stopped_at_cap"]:
        say(f"  Stopped at the ${answer_cap_usd:.2f} cap; the rest were not asked.")

    judging = []
    for model in models:
        path, done, total = write_replay(root, meta, model)
        if not done:
            say(f"{model} gave no answers, so there is nothing of its to judge.")
            continue
        say(f"Replay {meta['replays'][model]['suite']}: {done} of {total} answers to judge.")
        for judge, run_id in meta["replays"][model]["judge_runs"].items():
            judging.append(
                RunSpec(
                    run_id,
                    str(path),
                    [RECORDED],
                    grader="judge",
                    judge_model=judge,
                    cap_usd=cap_usd,
                    batch=meta["batch"],
                    poll_seconds=poll_seconds,
                )
            )
    if meta["batch"]:
        say(f"Judging in {len(judging)} batches at once; they usually end within the hour.")
        await asyncio.gather(*(_execute(client, queue, spec) for spec in judging))
    else:
        for spec in judging:
            say(f"Judging {Path(spec.suite_path).stem} with {spec.judge_model}.")
            await _execute(client, queue, spec)
    return compare(root, meta["run_id"])


def _summary(root: Path, run_id: str) -> dict[str, Any] | None:
    path = root / run_id / "summary.json"
    return json.loads(path.read_text()) if path.exists() else None


def _graded(root: Path, suite: str) -> dict[str, int]:
    return hand_scores(read_grades(root / "grades" / f"{suite}.jsonl"))


def compare(root: Path, run_id: str, disputes: str = "you") -> dict[str, Any]:
    """Every model's answers, settled by the panel, beside the suite's recorded answers.
    disputes: how disputes nobody has graded are settled (panel.DISPUTE_RULES)."""
    meta = json.loads((root / run_id / "compare.json").read_text())
    answering = _summary(root, run_id)
    by_model = {m["model"]: m for m in (answering or {}).get("models", [])}
    rows: list[dict[str, Any]] = []

    try:
        runs, result = panel(root, meta["suite"], _graded(root, meta["suite"]), disputes=disputes)
        spent = sum((_summary(root, r) or {}).get("spent_usd", 0.0) for _, r in runs)
        rows.append(_row("recorded", meta["suite"], result, None, spent, ""))
    except ValueError:
        pass  # the recorded answers have not had two judges

    for model in meta["models"]:
        replay = meta["replays"][model]
        judge_runs = list(replay["judge_runs"].values())
        summaries = [_summary(root, r) for r in judge_runs]
        answers = by_model.get(model)
        if answers is None:
            status = "answering"
        elif not answers["answered"]:
            status = f"no answers ({answers['failed']} failed), such as: {answers['first_error']}"
        elif not all(summaries):
            status = "judging"
        else:
            status = ""
        result = None
        if not status:
            _, result = panel(
                root,
                replay["suite"],
                _graded(root, replay["suite"]),
                ",".join(judge_runs),
                disputes=disputes,
            )
        spent = sum(s.get("spent_usd", 0.0) for s in summaries if s)
        rows.append(_row(model, replay["suite"], result, answers, spent, status))

    settled = [set(r["settled"]) for r in rows if r["settled"]]
    common = set.intersection(*settled) if settled else set()
    for r in rows:
        scores = [r["settled"][i] for i in common] if r["settled"] else []
        r["common_score"] = statistics.fmean((s - 1) / 4 for s in scores) if scores else None
        r["common_pass"] = sum(s >= PASS_SCORE for s in scores) / len(scores) if scores else None
    return {
        "run_id": run_id,
        "suite": meta["suite"],
        "judges": meta["judges"],
        "items": len(load_suite(meta["suite_path"]).items),
        "common": len(common),
        "disputes": disputes,
        "rows": rows,
    }


def _row(
    model: str,
    suite: str,
    result: dict[str, Any] | None,
    answers: dict[str, Any] | None,
    judge_spent: float,
    status: str,
) -> dict[str, Any]:
    return {
        "model": model,
        "suite": suite,
        "status": status,
        "answered": answers["answered"] if answers else None,
        "failed": answers["failed"] if answers else None,
        "first_error": answers.get("first_error", "") if answers else "",
        "answer_cost_usd": answers["cost_usd"] if answers else None,
        "p50_latency_ms": answers["p50_latency_ms"] if answers else None,
        "judge_cost_usd": judge_spent,
        "judged": result["items"] if result else None,
        "by_you": result["by_you"] if result else None,
        "by_rule": result["by_rule"] if result else None,
        "waiting": len(result["waiting"]) if result else None,
        "score": result["score"] if result else None,
        "pass": result["pass"] if result else None,
        "settled": result["settled"] if result else {},
    }


_RULES = {"higher": "the higher judge's score", "mean": "the judges' mean"}


def rule_note(rows: list[dict[str, Any]], rule: str) -> list[str]:
    """What a report should say about the disputes it settled without a person."""
    counted = [(r["model"], r.get("by_rule") or 0) for r in rows if r.get("by_rule")]
    if rule == "you" or not counted:
        return []
    each = ", ".join(f"{m.split('/', 1)[-1]} {n}" for m, n in counted)
    return [
        f"\nDisputes nobody graded are settled by {_RULES[rule]} ({each}), not by hand.",
        "A hand grade replaces it: evals.sh grade SUITE --disputed.",
    ]


def report(result: dict[str, Any]) -> str:
    def num(value: Any, fmt: str) -> str:
        return "-" if value is None else format(value, fmt)

    a, b = (j.split("/", 1)[-1] for j in result["judges"])
    head = (
        f"{'model':34} {'answered':>9} {'settled':>8} {'to grade':>9} {'score':>6} {'pass':>5}"
        f" {'same items':>11} {'answers':>9} {'judging':>8} {'p50 s':>6}"
    )
    lines = [
        f"{result['suite']}: {result['items']} prompts, every answer graded by {a} and {b}.",
        "",
        head,
        "-" * len(head),
    ]
    for r in result["rows"]:
        label = "recorded (in production)" if r["model"] == "recorded" else r["model"]
        if r["status"]:
            lines.append(f"{label:34} {r['status']}")
            continue
        answered = "-" if r["answered"] is None else f"{r['answered']}/{result['items']}"
        settled = len(r["settled"])
        same = (
            "-" if r["common_score"] is None else f"{r['common_score']:.3f} {r['common_pass']:.0%}"
        )
        cost = "-" if r["answer_cost_usd"] is None else f"${r['answer_cost_usd']:.2f}"
        judging = f"${r['judge_cost_usd']:.2f}"
        p50 = "-" if r["p50_latency_ms"] is None else f"{r['p50_latency_ms'] / 1000:.1f}"
        lines.append(
            f"{label:34} {answered:>9} {settled:>8} {r['waiting']:>9} {num(r['score'], '.3f'):>6}"
            f" {num(r['pass'], '.0%'):>5} {same:>11} {cost:>9} {judging:>8}"
            f" {p50:>6}"
        )
    lines += [
        "",
        "score and pass are over each model's own settled answers; same items is over the",
        f"{result['common']} prompts every model has a settled answer for, the fairer comparison.",
    ]
    for r in result["rows"]:
        if r["failed"]:
            lines.append(f"{r['model']}: {r['failed']} answers failed, such as: {r['first_error']}")
    lines += rule_note(result["rows"], result.get("disputes", "you"))
    waiting = [r for r in result["rows"] if r["waiting"]]
    if waiting:
        lines.append("\nGrade what the judges disagree on, then run this report again:")
        lines += [f"  evals.sh grade {r['suite']} --disputed   ({r['waiting']})" for r in waiting]
    return "\n".join(lines)
