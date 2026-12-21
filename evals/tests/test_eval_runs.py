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
from switchyard_evals import compare as comparing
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


def fake_judgment(judge: str, content: str) -> int:
    """judge gives 5 to the answer "4" (to 2 + 2) and 2 to the rest; judge-2, a softer one,
    also passes any other number, so the two disagree on right answers other than 4."""
    answer = content.split("## The answer to grade\n", 1)[1].split("\n", 1)[0].strip()
    if answer == "4":
        return 5
    return 4 if judge == "judge-2" and answer.isdigit() else 2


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
        self.judge_of: dict[str, str] = {}
        self.limits: list[tuple[str, int | None]] = []  # each call's model and answer limit

    async def submit_batch(  # type: ignore[no-untyped-def]
        self, model, requests, *, task, session, idempotency_key, max_cost_usd
    ) -> BatchState:
        assert model.startswith("judge") and task == "eval.judge"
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
        self.judge_of[batch_id] = model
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
            score = fake_judgment(self.judge_of[batch_id], messages[-1]["content"])
            reason = json.dumps({"score": score, "reason": "batched"})
            replies.append(BatchReply(custom_id, True, reason, 50, 10, self.cost / 2))
        return BatchState(batch_id, "ended", replies=tuple(replies))

    async def delete_batch(self, batch_id: str) -> None:
        self.deleted.add(batch_id)

    async def complete(self, model, messages, *, task, session, max_tokens=None) -> Reply:  # type: ignore[no-untyped-def]
        self.limits.append((model, max_tokens))
        content = messages[-1]["content"]
        if model.startswith("judge"):
            if self.judged >= self.judge_budget:
                raise ModelError("HTTP 429: this key has spent its daily budget", retryable=False)
            self.judged += 1
            score = fake_judgment(model, content)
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
        if model == "silent":  # answers, with nothing: as a model that thinks past its limit
            return Reply("", 20, 4096, self.cost, 12.0, "fake", model)
        if model == "agent":  # asks to read a file first, as an agent would
            return Reply("", 20, 30, self.cost, 1.0, "fake", model, ("read_file",))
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
    models = FakeModels(Counter())
    use(models, monkeypatch)
    spec = RunSpec(
        "judged", str(suite), ["right-1", "wrong"], grader="judge", judge_model="judge", cap_usd=5.0
    )
    summary = await run(env, spec, f"q-{uuid.uuid4()}")

    answers = {limit for model, limit in models.limits if model != "judge"}
    assert answers == {activities.ANSWER_MAX_TOKENS}, "an answer gets a real request's room"
    assert {limit for model, limit in models.limits if model == "judge"} == {None}, (
        "a judgment gets the client's own, short limit"
    )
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


async def test_models_are_compared_on_the_same_answers_by_both_judges(
    env, suite, results, monkeypatch
) -> None:
    calls: Counter[tuple[str, str]] = Counter()
    models = FakeModels(calls)
    use(models, monkeypatch)
    queue = f"q-{uuid.uuid4()}"
    meta = comparing.plan(
        results, "arith-cmp", str(suite), ["right-1", "wrong"], ["judge", "judge-2"], batch=True
    )

    async def compare() -> dict:
        async with make_worker(env.client, queue):
            return await comparing.compare_run(
                env.client,
                queue,
                results,
                meta,
                cap_usd=5.0,
                answer_cap_usd=5.0,
                poll_seconds=0.2,
                say=lambda _: None,
            )

    result = await compare()

    assert sum(calls.values()) == 12 and set(calls.values()) == {1}, "each model answers once"
    assert len(models.sent) == 4, "one batch per judge per model's answers"
    replay = (results / "suites" / "arith-right-1.jsonl").read_text().splitlines()
    replay = [json.loads(line) for line in replay]
    assert {r["answered_by"] for r in replay} == {"right-1"} and replay[1]["answer"] == "4"
    judged = meta["replays"]["right-1"]["judge_runs"]["judge"]
    graded = pq.read_table(results / judged / "results.parquet").to_pylist()
    assert {r["answered_by"] for r in graded} == {"right-1"}, "the judges graded its answers"

    rows = {r["model"]: r for r in result["rows"]}
    assert set(rows) == {"right-1", "wrong"}, "no recorded row: the suite has no answers"
    # judge fails every right answer but "4", which judge-2 passes: five disputes.
    assert rows["right-1"]["waiting"] == 5 and len(rows["right-1"]["settled"]) == 1
    assert rows["wrong"]["waiting"] == 0 and rows["wrong"]["score"] == 0.25
    assert rows["wrong"]["pass"] == 0.0 and result["common"] == 1
    assert "evals.sh grade arith-right-1 --disputed" in comparing.report(result)
    higher = comparing.compare(results, "arith-cmp", disputes="higher")
    by_higher = next(r for r in higher["rows"] if r["model"] == "right-1")
    assert by_higher["waiting"] == 0 and by_higher["by_rule"] == 5 and by_higher["pass"] == 1.0
    text = comparing.report(higher)
    assert "settled by the higher judge's score (right-1 5)" in text and "Grade what" not in text

    # You grade the five; the comparison, run again, settles them and pays for nothing new.
    grades = results / "grades" / "arith-right-1.jsonl"
    grades.parent.mkdir(parents=True, exist_ok=True)
    grades.write_text(
        "".join(json.dumps({"id": f"q{n}", "score": 4}) + "\n" for n in (1, 3, 4, 5, 6))
    )
    sent = len(models.sent)
    again = await compare()

    assert sum(calls.values()) == 12 and len(models.sent) == sent
    right = next(r for r in again["rows"] if r["model"] == "right-1")
    assert right["waiting"] == 0 and right["pass"] == 1.0
    assert right["score"] == pytest.approx((1.0 + 5 * 0.75) / 6)
    assert again["common"] == 6
    assert comparing.compare(results, "arith-cmp")["rows"] == again["rows"]

    # Scored offline: each model alone, and the best possible, which is right-1 throughout.
    from switchyard_evals import scoring
    from switchyard_gateway.config import GatewayConfig

    config = GatewayConfig.model_validate(
        {
            "providers": {"p": {"kind": "openai", "base_url": "http://p/v1"}},
            "routes": {"r": {"targets": [{"provider": "p", "model": "m"}]}},
            "pricing": {"p/m": {"input_per_mtok": 0, "output_per_mtok": 0}},
        }
    )
    scored = scoring.score_comparison(results, "arith-cmp", config, route="r", policies=[])
    by_name = {r["name"]: r for r in scored["rows"]}
    assert scored["items"] == 6 and set(by_name) == {"right-1", "wrong", scoring.BEST}
    assert by_name["right-1"]["pass"] == 1.0 and by_name["wrong"]["pass"] == 0.0
    assert by_name[scoring.BEST]["picks"] == {"right-1": 6}
    assert by_name["right-1"]["cost_usd"] == pytest.approx(0.006)

    # Another comparison does not overwrite these replays.
    other = comparing.plan(
        results, "arith-cmp2", str(suite), ["right-1"], ["judge", "judge-2"], batch=True
    )
    with pytest.raises(ValueError, match="from run arith-cmp already"):
        comparing.write_replay(results, other, "right-1")


def test_a_comparison_is_planned_once_and_checked(tmp_path) -> None:
    suite = tmp_path / "s.jsonl"
    suite.write_text(json.dumps(QUESTIONS[0]) + "\n")
    assert (
        comparing.replay_name("ensemble-20261220", "ollama-cloud/deepseek-v4-pro:0813")
        == "ensemble-20261220-deepseek-v4-pro-0813"
    )
    with pytest.raises(ValueError, match="two different judges"):
        comparing.plan(tmp_path, "s-1", str(suite), ["a"], ["j", "j"], False)
    with pytest.raises(ValueError, match="recorded answers"):
        comparing.plan(tmp_path, "s-1", str(suite), ["recorded"], ["j", "k"], False)
    meta = comparing.plan(tmp_path, "s-20261221-100000-ab12", str(suite), ["a/m"], ["j", "k"], True)
    assert meta["replays"]["a/m"]["judge_runs"] == {
        "j": "s-m-20261221-100000-ab12-judge1",
        "k": "s-m-20261221-100000-ab12-judge2",
    }
    again = comparing.plan(
        tmp_path, "s-20261221-100000-ab12", str(suite), ["a/m"], ["j", "k"], True
    )
    assert again == meta
    with pytest.raises(ValueError, match="start a new comparison"):
        comparing.plan(
            tmp_path, "s-20261221-100000-ab12", str(suite), ["a/m", "b"], ["j", "k"], True
        )


async def test_a_run_graded_by_nothing_only_answers(env, suite, results, monkeypatch) -> None:
    use(FakeModels(Counter()), monkeypatch)
    spec = RunSpec("answers", str(suite), ["right-1"], grader="none", cap_usd=5.0)
    summary = await run(env, spec, f"q-{uuid.uuid4()}")

    (entry,) = summary["models"]
    assert entry["answered"] == 6 and entry["mean_score"] is None and entry["pass_rate"] is None
    assert entry["p50_latency_ms"] == 12.0
    rows = pq.read_table(results / "answers" / "results.parquet").to_pylist()
    assert {r["score"] for r in rows} == {None} and {r["answer"] for r in rows} >= {"4"}


async def test_a_model_that_gives_no_answers_is_not_judged(
    env, suite, results, monkeypatch
) -> None:
    models = FakeModels(Counter())
    use(models, monkeypatch)
    queue = f"q-{uuid.uuid4()}"
    meta = comparing.plan(
        results, "arith-none", str(suite), ["right-1", "broken"], ["judge", "judge-2"], batch=True
    )
    async with make_worker(env.client, queue):
        result = await comparing.compare_run(
            env.client,
            queue,
            results,
            meta,
            cap_usd=5.0,
            answer_cap_usd=5.0,
            poll_seconds=0.2,
            say=lambda _: None,
        )

    assert len(models.sent) == 2, "only right-1's answers went to the judges"
    assert not (results / "suites" / "arith-broken.jsonl").exists()
    broken = next(r for r in result["rows"] if r["model"] == "broken")
    assert broken["status"].startswith("no answers (6 failed)")
    assert result["common"] == 1, "the items every model with answers has settled"
    assert "broken" in comparing.report(result)


async def test_an_empty_answer_is_judged_not_dropped(env, suite, results, monkeypatch) -> None:
    models = FakeModels(Counter())
    use(models, monkeypatch)
    queue = f"q-{uuid.uuid4()}"
    meta = comparing.plan(
        results, "arith-silent", str(suite), ["right-1", "silent"], ["judge", "judge-2"], batch=True
    )
    async with make_worker(env.client, queue):
        result = await comparing.compare_run(
            env.client,
            queue,
            results,
            meta,
            cap_usd=5.0,
            answer_cap_usd=5.0,
            poll_seconds=0.2,
            say=lambda _: None,
        )
    silent = next(r for r in result["rows"] if r["model"] == "silent")
    # Both judges see "(empty)" and give it 2: settled, low, and counted, not left out.
    assert len(silent["settled"]) == 6 and silent["score"] == 0.25 and silent["pass"] == 0.0
    judged = [m for sent in models.sent.values() for _, m in sent]
    assert any("## The answer to grade\n(empty)" in m[-1]["content"] for m in judged)


async def test_a_reply_that_only_asks_for_tools_is_counted_apart(
    env, suite, results, monkeypatch
) -> None:
    models = FakeModels(Counter())
    use(models, monkeypatch)
    spec = RunSpec("tools", str(suite), ["agent"], grader="none", cap_usd=5.0)
    summary = await run(env, spec, f"q-{uuid.uuid4()}")

    (entry,) = summary["models"]
    assert entry["answered"] == 0 and entry["failed"] == 6
    assert entry["first_error"] == f"{activities.TOOL_CALLS_ONLY} (read_file)"
    assert entry["cost_usd"] == pytest.approx(0.006), "what the replies cost is still counted"
