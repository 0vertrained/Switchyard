"""The run, as a Temporal workflow.

Items go out item by item, each to every model in turn, a few at a time. So when the cap stops
a run early, every model has answered about as much of the suite as the others. A new call
starts only while the run has spent less than its cap, which means a run can go over by what
is already in flight, never more; the eval key's daily budget at the gateway is the hard stop.

If the worker dies, Temporal replays the run on the next one: the calls it already recorded are
not made again, and the run folder covers a call paid for just before the crash.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from .activities import (
        answer_item,
        collect_judging,
        finish,
        judge_item,
        list_items,
        submit_judging,
    )
    from .shapes import (
        MAX_ATTEMPTS,
        Answered,
        Finish,
        ItemCall,
        JudgeBatchCall,
        JudgeCall,
        Judged,
        RunSpec,
    )

CALLS = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=MAX_ATTEMPTS,
)
# Long enough for a 32,000-token answer from a model that thinks first, and within the
# gateway's own 30 minutes for a call.
CALL_TIMEOUT = timedelta(minutes=35)
# Calls beat every few seconds; one that stops beating this long is moved to another worker.
HEARTBEAT_TIMEOUT = timedelta(seconds=30)
# Checks on a batch that may fail in a row (the gateway restarting, say) before it is given up.
POLL_MISSES = 10


@workflow.defn
class EvalRun:
    def __init__(self) -> None:
        self.spent = 0.0
        self.answered = 0
        self.judged = 0

    @workflow.query
    def progress(self) -> dict[str, Any]:
        return {"spent_usd": self.spent, "answered": self.answered, "judged": self.judged}

    @workflow.run
    async def run(self, spec: RunSpec) -> dict[str, Any]:
        item_ids = await workflow.execute_activity(
            list_items, spec.suite_path, start_to_close_timeout=timedelta(minutes=2)
        )
        calls = [
            ItemCall(spec.run_id, spec.suite_path, item_id, model)
            for item_id in item_ids
            for model in spec.models
        ]
        errors: list[str] = []
        answers = await self._spend(spec, calls, self._answer, errors)
        not_run = len(calls) - len(answers)
        if spec.grader == "judge" and spec.judge_model:
            judging = [
                JudgeCall(spec.run_id, spec.suite_path, a.item_id, a.model, spec.judge_model)
                for a in answers
                if a.ok
            ]
            if spec.batch:
                await self._judge_in_batches(spec, judging, errors)
            else:
                await self._spend(spec, judging, self._judge, errors)
        return await workflow.execute_activity(
            finish,
            Finish(spec, self.spent, not_run, self.spent >= spec.cap_usd, errors[:20]),
            start_to_close_timeout=timedelta(minutes=10),
        )

    async def _spend(
        self, spec: RunSpec, work: list[Any], start: Any, errors: list[str]
    ) -> list[Any]:
        """Run the work a few at a time while the run is under its cap."""
        results: list[Any] = []
        queue = list(reversed(work))
        running: set[asyncio.Task[Any]] = set()
        while queue or running:
            while queue and len(running) < spec.concurrency and self.spent < spec.cap_usd:
                running.add(asyncio.ensure_future(start(queue.pop(), errors)))
            if not running:
                break  # the cap is reached and nothing is in flight
            finished, pending = await workflow.wait(running, return_when=asyncio.FIRST_COMPLETED)
            running = set(pending)
            for task in finished:
                result = task.result()
                self.spent += result.cost_usd
                results.append(result)
        return results

    async def _judge_in_batches(
        self, spec: RunSpec, judging: list[JudgeCall], errors: list[str]
    ) -> None:
        """Send every judgment at once, then check on the batches until they have ended. The
        run's cap is applied when they are sent: each batch's worst case must fit."""
        call = JudgeBatchCall(
            spec.run_id,
            spec.suite_path,
            spec.judge_model,
            [[c.item_id, c.model] for c in judging],
            max(0.0, spec.cap_usd - self.spent),
        )
        try:
            sent = await workflow.execute_activity(
                submit_judging,
                call,
                start_to_close_timeout=CALL_TIMEOUT,
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=CALLS,
            )
        except ActivityError as err:
            errors.append(f"sending the judgments: {err.cause or err}")
            return
        self._count(sent.judged)
        errors.extend(sent.errors)
        waiting = {batch.batch_id: batch for batch in sent.batches}
        misses: dict[str, int] = {}
        while waiting:
            await workflow.sleep(timedelta(seconds=spec.poll_seconds))
            for batch_id, batch in list(waiting.items()):
                try:
                    got = await workflow.execute_activity(
                        collect_judging,
                        batch,
                        start_to_close_timeout=CALL_TIMEOUT,
                        heartbeat_timeout=HEARTBEAT_TIMEOUT,
                        retry_policy=CALLS,
                    )
                except ActivityError as err:
                    misses[batch_id] = misses.get(batch_id, 0) + 1
                    if misses[batch_id] >= POLL_MISSES:
                        errors.append(f"batch {batch_id}: gave up checking: {err.cause or err}")
                        del waiting[batch_id]
                    continue
                misses.pop(batch_id, None)
                if got.done:
                    self._count(got.judged)
                    del waiting[batch_id]

    def _count(self, judged: list[Judged]) -> None:
        for judgment in judged:
            self.spent += judgment.cost_usd
            self.judged += 1 if judgment.ok else 0

    async def _answer(self, call: ItemCall, errors: list[str]) -> Answered:
        try:
            result = await workflow.execute_activity(
                answer_item,
                call,
                start_to_close_timeout=CALL_TIMEOUT,
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=CALLS,
            )
        except ActivityError as err:
            reason = str(err.cause or err)
            errors.append(f"{call.model} on {call.item_id}: {reason}")
            return Answered(call.item_id, call.model, False, 0.0, reason)
        self.answered += 1
        return result

    async def _judge(self, call: JudgeCall, errors: list[str]) -> Judged:
        try:
            result = await workflow.execute_activity(
                judge_item,
                call,
                start_to_close_timeout=CALL_TIMEOUT,
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=CALLS,
            )
        except ActivityError as err:
            reason = str(err.cause or err)
            errors.append(f"judging {call.model} on {call.item_id}: {reason}")
            return Judged(call.item_id, call.model, False, error=reason)
        self.judged += 1
        return result
