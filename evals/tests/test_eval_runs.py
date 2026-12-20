"""Whole runs on a real Temporal dev server, with fake models in place of the gateway.

What Phase 3 promises: a run across four models finishes, it stops starting calls at its cap,
a judge can grade, and a worker killed part-way is replaced without paying again for the
answers already given.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pyarrow.parquet as pq
import pytest
import pytest_asyncio
from switchyard_evals import activities
from switchyard_evals.cli import make_worker
from switchyard_evals.client import BatchReply, BatchState, ModelError, Reply
from switchyard_evals.shapes import RunSpec
from switchyard_evals.workflows import EvalRun
from temporalio.testing import WorkflowEnvironment

QUESTIONS = [
    {
        "id": f"q{n}",
        "prompt": f"What is {n} + {n}? Reply with the number only.",
        "reference": str(2 * n),
    }
    for n in range(1, 7)
]
MODELS = ["right-1", "right-2", "wrong", "flaky"]


class FakeModels:
    """Right answers from models named right-*, wrong ones from the rest. "flaky" fails its
    first try at every item; "broken" always fails, for good."""

    def __init__(self, calls: Counter[tuple[str, str]], cost: float = 0.001) -> None:
        self.calls = calls
        self.cost = cost
        self.tries: Counter[tuple[str, str]] = Counter()
        self.block_after = 10**9
        self.judge_budget = 10**9  # judgments allowed before the key's budget is spent
        self.judged = 0
        # The gateway's batches: what each was sent, how often it was asked about, and
        # which were deleted. A batch ends on the second time it is asked about.
        self.sent: dict[str, list[tuple[str, list[dict[str, str]]]]] = {}
        self.by_name: dict[str, str] = {}
        self.polls: Counter[str] = Counter()
        self.deleted: set[str] = set()
        self.worst_each = 0.01  # each batched judgment's worst case

    async def submit_batch(  # type: ignore[no-untyped-def]
        self, model, requests, *, task, session, idempotency_key, max_cost_usd
    ) -> BatchState:
        assert model == "judge" and task == "eval.judge"
        estimate = len(requests) * self.worst_each
        if idempotency_key in self.by_name:
            return BatchState(self.by_name[idempotency_key], "submitted", estimate)
        if estimate > max_cost_usd:
            raise ModelError(
                f"HTTP 400: this batch could cost up to ${estimate:.4f}, more than "
                f"max_cost_usd (${max_cost_usd:.4f})",
                retryable=False,
            )
        batch_id = f"batch_{len(self.sent) + 1}"
        self.sent[batch_id] = list(requests)
        self.by_name[idempotency_key] = batch_id
        return BatchState(batch_id, "submitted", estimate)

    async def batch(self, batch_id: str) -> BatchState:
        if batch_id in self.deleted:
            return BatchState(batch_id, "deleted")
        self.polls[batch_id] += 1
        if self.polls[batch_id] < 2:
            return BatchState(batch_id, "in_progress")
        replies = []
        for custom_id, messages in self.sent[batch_id]:
            score = 5 if "## The answer to grade\n4" in messages[-1]["content"] else 2
            reason = json.dumps({"score": score, "reason": "batched"})
            replies.append(BatchReply(custom_id, True, reason, 50, 10, self.cost / 2))
        return BatchState(batch_id, "ended", replies=tuple(replies))

    async def delete_batch(self, batch_id: str) -> None:
        self.deleted.add(batch_id)

    async def complete(self, model, messages, *, task, session) -> Reply:  # type: ignore[no-untyped-def]
        content = messages[-1]["content"]
        if model == "judge":
            if self.judged >= self.judge_budget:
                raise ModelError("HTTP 429: this key has spent its daily budget", retryable=False)
            self.judged += 1
            score = 5 if "## The answer to grade\n4" in content else 2
            return Reply(
                json.dumps({"score": score, "reason": "fake"}),
                50,
                10,
                self.cost,
                5.0,
                "fake",
                model,
            )
        if sum(self.calls.values()) >= self.block_after:
            await asyncio.Event().wait()  # stands in for a worker that dies mid-call
        key = (model, content)
        self.tries[key] += 1
        if model == "flaky" and self.tries[key] == 1:
            raise ModelError("HTTP 503: overloaded", retryable=True)
        if model == "broken":
            raise ModelError("HTTP 403: this key may not call broken", retryable=False)
        self.calls[key] += 1
        n = int(content.split()[2])
        text = str(2 * n) if model.startswith("right") else "I am not sure"
        return Reply(text, 20, 3, self.cost, 12.0, "fake", model)


@pytest.fixture
def suite(tmp_path: Path) -> Path:
    path = tmp_path / "arith.jsonl"
    path.write_text("\n".join(json.dumps(q) for q in QUESTIONS))
    return path


@pytest.fixture(autouse=True)
def results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SWITCHYARD_EVALS_RESULTS", str(tmp_path / "runs"))
    activities.reset_models()
    return tmp_path / "runs"


@pytest_asyncio.fixture
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_local()
    yield environment
    await environment.shutdown()


def use(models: FakeModels, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(activities, "models_factory", lambda: models)
    activities.reset_models()


async def run(env: WorkflowEnvironment, spec: RunSpec, queue: str) -> dict:
    async with make_worker(env.client, queue):
        return await env.client.execute_workflow(
            EvalRun.run, spec, id=spec.run_id, task_queue=queue, run_timeout=timedelta(hours=1)
        )


async def test_a_run_across_four_models_finishes(env, suite, results, monkeypatch) -> None:
    calls: Counter[tuple[str, str]] = Counter()
    use(FakeModels(calls), monkeypatch)
    spec = RunSpec("four", str(suite), MODELS, grader="exact", cap_usd=5.0)
    summary = await run(env, spec, f"q-{uuid.uuid4()}")

    scores = {m["model"]: m for m in summary["models"]}
    assert scores["right-1"]["mean_score"] == 1.0 and scores["right-2"]["pass_rate"] == 1.0
    assert scores["wrong"]["mean_score"] == 0.0
    assert scores["flaky"]["answered"] == 6, "a failed try is asked again"
    assert all(count == 1 for count in calls.values()), "each answer is paid for once"
    assert summary["spent_usd"] == pytest.approx(0.001 * 24) and not summary["stopped_at_cap"]

    rows = pq.read_table(results / "four" / "results.parquet").to_pylist()
    assert len(rows) == 24 and {r["status"] for r in rows} == {"answered"}
    assert json.loads((results / "four" / "summary.json").read_text())["run_id"] == "four"


async def test_a_run_stops_starting_calls_at_its_cap(env, suite, monkeypatch) -> None:
    calls: Counter[tuple[str, str]] = Counter()
    use(FakeModels(calls, cost=0.01), monkeypatch)
    spec = RunSpec("capped", str(suite), ["right-1", "wrong"], cap_usd=0.05, concurrency=1)
    summary = await run(env, spec, f"q-{uuid.uuid4()}")

    assert sum(calls.values()) == 5
    assert summary["stopped_at_cap"] and summary["not_run"] == 7
    done = {m["model"]: m["answered"] for m in summary["models"]}
    assert done == {"right-1": 3, "wrong": 2}, "models share the cut evenly"


async def test_a_call_that_cannot_succeed_is_recorded_and_the_run_goes_on(
    env, suite, monkeypatch
) -> None:
    use(FakeModels(Counter()), monkeypatch)
    spec = RunSpec("broken", str(suite), ["right-1", "broken"], cap_usd=5.0)
    summary = await run(env, spec, f"q-{uuid.uuid4()}")

    broken = next(m for m in summary["models"] if m["model"] == "broken")
    assert broken["failed"] == 6 and broken["mean_score"] == 0.0


async def test_a_judge_grades_the_answers(env, suite, results, monkeypatch) -> None:
    use(FakeModels(Counter()), monkeypatch)
    spec = RunSpec(
        "judged", str(suite), ["right-1", "wrong"], grader="judge", judge_model="judge", cap_usd=5.0
    )
    summary = await run(env, spec, f"q-{uuid.uuid4()}")

    scores = {m["model"]: m for m in summary["models"]}
    # The fake judge gives 5 only to the answer "4" (to 2 + 2), and 2 to the rest.
    assert scores["right-1"]["pass_rate"] == pytest.approx(1 / 6)
    assert scores["wrong"]["pass_rate"] == 0.0
    assert scores["right-1"]["judge_cost_usd"] == pytest.approx(0.006)
    rows = pq.read_table(results / "judged" / "results.parquet").to_pylist()
    assert {r["judge_reason"] for r in rows} == {"fake"}


async def test_a_killed_worker_is_replaced_without_paying_again(env, suite, monkeypatch) -> None:
    calls: Counter[tuple[str, str]] = Counter()
    models = FakeModels(calls)
    use(models, monkeypatch)
    spec = RunSpec("resumed", str(suite), ["right-1", "right-2"], cap_usd=5.0, concurrency=2)
    queue = f"q-{uuid.uuid4()}"

    models.block_after = 5  # then calls hang, as on a machine that is about to die
    first = make_worker(env.client, queue)
    worker_task = asyncio.create_task(first.run())
    handle = await env.client.start_workflow(
        EvalRun.run, spec, id=spec.run_id, task_queue=queue, run_timeout=timedelta(hours=1)
    )
    while sum(calls.values()) < 5:  # noqa: ASYNC110 - the fake has no event to wait on
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.3)
    await first.shutdown()
    await worker_task
    paid_before = sum(calls.values())

    models.block_after = 10**9
    activities.reset_models()
    async with make_worker(env.client, queue):
        summary = await handle.result()

    assert paid_before == 5
    assert sum(calls.values()) == 12 and all(count == 1 for count in calls.values())
    assert all(m["answered"] == 6 for m in summary["models"])


async def test_recorded_answers_are_graded_without_asking_again(env, tmp_path, monkeypatch) -> None:
    calls: Counter[tuple[str, str]] = Counter()
    models = FakeModels(calls)
    use(models, monkeypatch)
    suite = tmp_path / "recorded.jsonl"
    suite.write_text(
        "\n".join(json.dumps({**q, "answer": "4" if q["id"] == "q2" else "?"}) for q in QUESTIONS)
    )
    spec = RunSpec(
        "recorded", str(suite), ["recorded"], grader="judge", judge_model="judge", cap_usd=5.0
    )
    summary = await run(env, spec, f"q-{uuid.uuid4()}")

    assert not calls, "no model is asked for an answer the suite already holds"
    recorded = summary["models"][0]
    assert recorded["answered"] == 6 and recorded["cost_usd"] == 0.0
    assert recorded["pass_rate"] == pytest.approx(1 / 6) and recorded["judge_cost_usd"] > 0


async def test_judgments_a_spent_budget_refused_are_left_out_then_made_on_a_rerun(
    env, tmp_path, results, monkeypatch
) -> None:
    models = FakeModels(Counter())
    models.judge_budget = 2
    use(models, monkeypatch)
    suite = tmp_path / "recorded.jsonl"
    suite.write_text("\n".join(json.dumps({**q, "answer": "4"}) for q in QUESTIONS))
    spec = RunSpec(
        "spent",
        str(suite),
        ["recorded"],
        grader="judge",
        judge_model="judge",
        cap_usd=5.0,
        concurrency=1,
    )
    first = (await run(env, spec, f"q-{uuid.uuid4()}"))["models"][0]
    # Two judged (both 5s); four refused, which are not failures of the answers.
    assert first["unjudged"] == 4 and "daily budget" in first["first_judge_error"]
    assert first["mean_score"] == 1.0 and first["pass_rate"] == 1.0

    models.judge_budget = 10**9  # the budget is raised, and the same run goes again
    activities.reset_models()
    again = (await run(env, spec, f"q-{uuid.uuid4()}"))["models"][0]
    assert models.judged == 6, "only the four refused are judged again"
    assert again["unjudged"] == 0
    rows = pq.read_table(results / "spent" / "results.parquet").to_pylist()
    assert all(r["judge_score"] == 5 and r["judge_error"] == "" for r in rows)


async def test_a_judge_grades_in_batches_at_half_the_price(
    env, suite, results, monkeypatch
) -> None:
    models = FakeModels(Counter())
    use(models, monkeypatch)
    spec = RunSpec(
        "batched",
        str(suite),
        ["right-1", "wrong"],
        grader="judge",
        judge_model="judge",
        cap_usd=5.0,
        batch=True,
        poll_seconds=0.2,
    )
    summary = await run(env, spec, f"q-{uuid.uuid4()}")

    assert models.judged == 0, "no judgment was asked for one at a time"
    (batch_id,) = models.sent
    assert len(models.sent[batch_id]) == 12, "every answer in one batch"
    assert models.polls[batch_id] >= 2, "the run waited for the batch to end"
    assert models.deleted == {batch_id}, "and deleted it once the judgments were saved"
    scores = {m["model"]: m for m in summary["models"]}
    assert scores["right-1"]["pass_rate"] == pytest.approx(1 / 6)
    assert scores["wrong"]["pass_rate"] == 0.0
    assert scores["right-1"]["judge_cost_usd"] == pytest.approx(0.003), "half of 0.006"
    rows = pq.read_table(results / "batched" / "results.parquet").to_pylist()
    assert {r["judge_reason"] for r in rows} == {"batched"}


async def test_a_batch_whose_worst_case_is_over_the_cap_is_not_sent(
    env, tmp_path, results, monkeypatch
) -> None:
    models = FakeModels(Counter())
    use(models, monkeypatch)
    suite = tmp_path / "recorded.jsonl"
    suite.write_text("\n".join(json.dumps({**q, "answer": "4"}) for q in QUESTIONS))
    spec = RunSpec(
        "capped",
        str(suite),
        ["recorded"],
        grader="judge",
        judge_model="judge",
        cap_usd=0.05,  # six judgments could cost up to $0.06
        batch=True,
        poll_seconds=0.2,
    )
    first = await run(env, spec, f"q-{uuid.uuid4()}")
    assert not models.sent
    assert first["models"][0]["unjudged"] == 6
    assert "raise --cap" in first["models"][0]["first_judge_error"]

    spec.cap_usd = 1.0  # a higher cap, and the same run goes again
    again = (await run(env, spec, f"q-{uuid.uuid4()}"))["models"][0]
    assert again["unjudged"] == 0 and again["pass_rate"] == 1.0
    assert len(models.sent) == 1
