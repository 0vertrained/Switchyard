"""switchyard-evals: run the worker, start a run, read a run's results.

    switchyard-evals worker
    switchyard-evals run SUITE --models a,b,c [--grader exact] [--judge MODEL] [--cap 1.00]
    switchyard-evals report RUN_ID
    switchyard-evals grade SUITE [--grades GRADES.jsonl] [--order balanced] [--target 100]
    switchyard-evals agreement RUN_ID_OR_SUITE [--grades GRADES.jsonl]

A suite's recorded answers, such as those Switchyard sampled from production, are run under
the model name "recorded": graded, never asked for again. Grade some by hand with `grade`,
have a judge grade them with `run SUITE --models recorded --grader judge --judge MODEL`, and
`agreement` says how far the judge's scores match yours.

Settings come from the environment:
    TEMPORAL_ADDRESS          where Temporal is (default localhost:7233)
    SWITCHYARD_EVALS_URL      the gateway, up to /v1 (the worker only)
    SWITCHYARD_EVALS_KEY      a gateway key for the models under test (the worker only)
    SWITCHYARD_EVALS_RESULTS  where runs are written (default data/evals)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
from datetime import UTC, datetime
from pathlib import Path

from temporalio.client import Client
from temporalio.worker import Worker

from . import activities
from .agreement import agreement, hand_scores, judge_scores, read_grades
from .agreement import report as agreement_report
from .graders import GRADERS
from .grading import ORDERS, serve
from .report import table
from .shapes import TASK_QUEUE, RunSpec
from .workflows import EvalRun

ACTIVITIES = [
    activities.list_items,
    activities.answer_item,
    activities.judge_item,
    activities.finish,
]


async def connect(wait_seconds: float | None = 300.0) -> Client:
    """Connect to Temporal, waiting while it starts: its first start can take minutes. A worker
    waits as long as it takes (wait_seconds=None); a command gives up after five minutes."""
    address = os.environ.get("TEMPORAL_ADDRESS", "localhost:7233")
    loop = asyncio.get_running_loop()
    deadline = None if wait_seconds is None else loop.time() + wait_seconds
    told = False
    while True:
        try:
            return await Client.connect(address)
        except RuntimeError:
            if deadline is not None and loop.time() > deadline:
                raise
            if not told:
                print(f"Waiting for Temporal at {address}...", flush=True)
                told = True
            await asyncio.sleep(3)


def make_worker(client: Client, task_queue: str = TASK_QUEUE) -> Worker:
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[EvalRun],
        activities=ACTIVITIES,
        max_concurrent_activities=16,
    )


async def _worker() -> None:
    client = await connect(wait_seconds=None)
    print(f"Eval worker on {TASK_QUEUE}, writing to {activities.results_root()}.", flush=True)
    await make_worker(client).run()


def new_run_id(suite: str) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"{suite}-{stamp}-{secrets.token_hex(2)}"


async def _run(args: argparse.Namespace) -> int:
    suite = Path(args.suite)
    if args.grader == "judge" and not args.judge:
        print("A judge-graded run needs --judge MODEL.", file=sys.stderr)
        return 2
    spec = RunSpec(
        run_id=args.run_id or new_run_id(suite.stem),
        suite_path=str(suite),
        models=[m.strip() for m in args.models.split(",") if m.strip()],
        grader=args.grader,
        judge_model=args.judge or "",
        cap_usd=args.cap,
        concurrency=args.concurrency,
    )
    client = await connect()
    handle = await client.start_workflow(
        EvalRun.run, spec, id=f"eval-{spec.run_id}", task_queue=TASK_QUEUE
    )
    print(f"Started run {spec.run_id}: {len(spec.models)} models, cap ${spec.cap_usd:.2f}.")
    if args.no_wait:
        return 0
    summary = await handle.result()
    print(table(summary))
    print(f"\nResults: {activities.run_dir(spec.run_id) / 'results.parquet'}")
    return 0


def _report(run_id: str) -> int:
    path = activities.run_dir(run_id) / "summary.json"
    if not path.exists():
        print(f"No summary at {path}: the run has not finished, or is elsewhere.", file=sys.stderr)
        return 1
    print(table(json.loads(path.read_text())))
    return 0


def grades_for(suite: str) -> Path:
    """Where a suite's hand grades are kept unless --grades says otherwise."""
    return activities.results_root() / "grades" / f"{suite}.jsonl"


def latest_judge_run(suite: str) -> str | None:
    """The newest finished judge-graded run of a suite, by its run id."""
    runs = []
    for summary in activities.results_root().glob(f"{suite}-*/summary.json"):
        data = json.loads(summary.read_text())
        if data.get("suite") == suite and data.get("grader") == "judge":
            runs.append(data["run_id"])
    return max(runs, default=None)  # run ids sort by their start time


def _grade(args: argparse.Namespace) -> int:
    args.grades = args.grades or str(grades_for(Path(args.suite).stem))
    server = serve(args.suite, args.grades, args.host, args.port, args.order, args.target)
    shown = "localhost" if args.host in ("0.0.0.0", "127.0.0.1") else args.host  # noqa: S104
    print(f"Grading {Path(args.suite).name} at http://{shown}:{args.port}  (Ctrl+C to stop)")
    print(f"Grades are saved to {args.grades} as you give them.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _agreement(args: argparse.Namespace) -> int:
    run_id = args.run
    if not (activities.run_dir(run_id) / "summary.json").exists():
        run_id = latest_judge_run(args.run)
        if not run_id:
            print(f"No finished judge-graded run of {args.run}.", file=sys.stderr)
            return 1
    summary = json.loads((activities.run_dir(run_id) / "summary.json").read_text())
    grades = Path(args.grades) if args.grades else grades_for(summary["suite"])
    human = hand_scores(read_grades(grades))
    if not human:
        print(f"No hand grades at {grades}. Grade some first.", file=sys.stderr)
        return 1
    results = activities.run_dir(run_id) / "results.parquet"
    print(f"Run {run_id}, judged by {summary['judge_model'] or 'no judge'}; grades from {grades}.")
    print(agreement_report(agreement(human, judge_scores(results, args.model))))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="switchyard-evals", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("worker", help="run a worker")
    run = commands.add_parser("run", help="start a run and wait for it")
    run.add_argument("suite", help="a .parquet or .jsonl suite")
    run.add_argument("--models", required=True, help="comma-separated, as the gateway names them")
    run.add_argument("--grader", choices=GRADERS, default="exact")
    run.add_argument("--judge", help="the model that grades, for --grader judge")
    run.add_argument("--cap", type=float, default=1.0, help="the most to spend, in dollars")
    run.add_argument("--concurrency", type=int, default=4)
    run.add_argument("--run-id")
    run.add_argument("--no-wait", action="store_true")
    report = commands.add_parser("report", help="print a finished run's summary")
    report.add_argument("run_id")
    grade = commands.add_parser("grade", help="a web page to grade a suite's answers by hand")
    grade.add_argument("suite")
    grade.add_argument("--grades", help="JSON Lines; by default grades/SUITE.jsonl by the results")
    grade.add_argument("--host", default="127.0.0.1")
    grade.add_argument("--port", type=int, default=8899)
    grade.add_argument(
        "--order",
        choices=ORDERS,
        default="balanced",
        help="balanced: one item from each task in turn (default); task: grouped; suite: as filed",
    )
    grade.add_argument("--target", type=int, default=100, help="how many grades to aim for")
    agree = commands.add_parser("agreement", help="a judge's scores beside your grades")
    agree.add_argument("run", help="a judge-graded run, or a suite for its newest such run")
    agree.add_argument("--grades", help="JSON Lines; by default the suite's own grades")
    agree.add_argument("--model", default="recorded", help="whose answers to compare")
    args = parser.parse_args(argv)
    if args.command == "worker":
        asyncio.run(_worker())
        return 0
    if args.command == "run":
        args.suite = os.path.abspath(args.suite)  # the worker may run elsewhere in the tree
        return asyncio.run(_run(args))
    if args.command == "grade":
        return _grade(args)
    if args.command == "agreement":
        return _agreement(args)
    return _report(args.run_id)


if __name__ == "__main__":
    sys.exit(main())
