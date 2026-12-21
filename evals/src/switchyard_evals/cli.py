"""switchyard-evals: run the worker, start a run, read a run's results.

    switchyard-evals worker
    switchyard-evals run SUITE --models a,b,c [--grader exact] [--judge MODEL] [--cap 1.00]
                                [--batch]
    switchyard-evals report RUN_ID
    switchyard-evals grade SUITE [--grades GRADES.jsonl] [--order balanced] [--target 100]
    switchyard-evals agreement RUN_ID_OR_SUITE [--grades GRADES.jsonl]
    switchyard-evals panel SUITE [--runs RUN_A,RUN_B] [--grades GRADES.jsonl]
    switchyard-evals grade SUITE --disputed [--runs RUN_A,RUN_B]
    switchyard-evals compare-run SUITE --models a,b [--judges J1,J2] [--batch] [--cap 12]
                                 [--answer-cap 20] [--run-id RUN]
    switchyard-evals compare RUN
    switchyard-evals score-policies RUN --config CONFIG.yaml [--route ensemble] [--policy NAME]
                                    [--recorded-as provider/model]
    switchyard-evals baseline RUN_ID
    switchyard-evals gate RUN_ID [--baseline RUN_ID_OR_FILE] [--max-drop 0.05] [--max-cost-rise 0.2]

A suite's recorded answers, such as those Switchyard sampled from production, are run under
the model name "recorded": graded, never asked for again. Grade some by hand with `grade`,
have a judge grade them with `run SUITE --models recorded --grader judge --judge MODEL`, and
`agreement` says how far the judge's scores match yours. With --batch the judge's calls go
through the provider's batch API at half the price; they usually end within the hour.

Or let two judges grade it, each in a run of its own, and grade only the answers they disagree on:
`grade SUITE --disputed` shows just those, and `panel` says how far the judges agree, settles
each answer by them or by you, and scores the suite.

To compare models on a suite's prompts, `compare-run` has each model answer once, makes a suite of
each model's answers, and has both judges grade every one; `compare` puts them side by side, with
the suite's recorded answers (see compare.py). `score-policies` asks what the gateway's routing
policies would have picked for each of those prompts, and how well and at what cost those picks
answered, beside each model alone and the best any router could do (see scoring.py).

`baseline` keeps a finished run as the one later runs of its suite are measured against, and
`gate` fails (exit 1) when a run does worse than that baseline, or says it cannot tell (exit 3)
when the two share too few items.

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
from . import compare as comparing
from .agreement import agreement, hand_scores, judge_scores, read_grades
from .agreement import report as agreement_report
from .gate import EXIT_CODES, GateError, Limits, baseline_path, compare, read_rows, save_baseline
from .gate import report as gate_report
from .graders import GRADERS
from .grading import ORDERS, serve
from .panel import DISPUTE_RULES, disputed_ids, panel
from .panel import report as panel_report
from .report import table
from .shapes import TASK_QUEUE, RunSpec
from .workflows import EvalRun

ACTIVITIES = [
    activities.list_items,
    activities.answer_item,
    activities.judge_item,
    activities.submit_judging,
    activities.collect_judging,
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
        batch=args.batch,
    )
    client = await connect()
    handle = await client.start_workflow(
        EvalRun.run, spec, id=f"eval-{spec.run_id}", task_queue=TASK_QUEUE
    )
    print(f"Started run {spec.run_id}: {len(spec.models)} models, cap ${spec.cap_usd:.2f}.")
    if spec.batch:
        print("Judging in batches: they usually end within the hour, and can take up to a day.")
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
    suite = Path(args.suite).stem
    args.grades = args.grades or str(grades_for(suite))
    only = None
    if args.disputed:
        try:
            only = disputed_ids(activities.results_root(), suite, args.runs)
        except ValueError as err:
            print(f"Cannot find the disputed answers: {err}.", file=sys.stderr)
            return 1
        if not only:
            print("The two judges agree on every answer: nothing to grade.")
            return 0
        print(f"{len(only)} answers the two judges disagree on.")
    server = serve(args.suite, args.grades, args.host, args.port, args.order, args.target, only)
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


def _panel(args: argparse.Namespace) -> int:
    grades = Path(args.grades) if args.grades else grades_for(args.suite)
    try:
        runs, result = panel(
            activities.results_root(), args.suite, hand_scores(read_grades(grades)), args.runs
        )
    except ValueError as err:
        print(f"Cannot compare judges: {err}.", file=sys.stderr)
        return 1
    print(f"Runs {runs[0][1]} and {runs[1][1]}; your grades from {grades}.")
    print(panel_report(runs, result))
    return 0


async def _compare_run(args: argparse.Namespace) -> int:
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    judges = [j.strip() for j in args.judges.split(",") if j.strip()]
    suite = Path(args.suite)
    run_id = args.run_id or new_run_id(suite.stem)
    root = activities.results_root()
    try:
        meta = comparing.plan(root, run_id, str(suite), models, judges, args.batch)
    except ValueError as err:
        print(f"Cannot compare: {err}.", file=sys.stderr)
        return 2
    print(
        f"Comparison {run_id}. If this stops, the same command with --run-id {run_id} picks it up."
    )
    print(f"Its report at any point: compare {run_id} (evals.sh compare {run_id} --report)\n")
    client = await connect()
    try:
        result = await comparing.compare_run(
            client,
            TASK_QUEUE,
            root,
            meta,
            cap_usd=args.cap,
            answer_cap_usd=args.answer_cap,
            concurrency=args.concurrency,
        )
    except ValueError as err:
        print(f"Cannot compare: {err}.", file=sys.stderr)
        return 1
    print()
    print(comparing.report(result))
    return 0


def _compare(run_id: str, disputes: str) -> int:
    if not (activities.run_dir(run_id) / "compare.json").exists():
        print(f"No comparison {run_id}: start one with compare-run.", file=sys.stderr)
        return 1
    print(comparing.report(comparing.compare(activities.results_root(), run_id, disputes)))
    return 0


DISPUTES_HELP = (
    "how disputes nobody graded are settled: you (they wait), higher (the higher judge's score, "
    "which matched hand grades best), or mean"
)


def _missing_comparisons(run_ids: str) -> str:
    """The first of comma-separated comparison runs that does not exist, or ""."""
    for run_id in (r for r in run_ids.split(",") if r):
        if not (activities.run_dir(run_id) / "compare.json").exists():
            return run_id
    return ""


def _read_costs(path: str | None) -> dict[str, float] | None:
    """JSON lines of request_id and cost_usd, such as warehouse.sh sql --jsonl prints."""
    if not path:
        return None
    rows = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    return {r["request_id"]: float(r["cost_usd"]) for r in rows if r.get("cost_usd") is not None}


def _learn_policy(args: argparse.Namespace) -> int:
    from switchyard_gateway.config import load_config

    from . import learn

    missing = _missing_comparisons(args.run_id)
    if missing:
        print(f"No comparison {missing}: start one with compare-run.", file=sys.stderr)
        return 1
    try:
        config = load_config(Path(args.config))
        result = learn.learn_from(
            activities.results_root(),
            [r for r in args.run_id.split(",") if r],
            config,
            route=args.route,
            name=args.name,
            tolerance=args.tolerance,
            models=[m for m in (args.models or "").split(",") if m] or None,
            disputes=args.disputes,
            recorded_costs=_read_costs(args.recorded_costs),
        )
    except (OSError, ValueError, KeyError) as err:
        print(f"Cannot learn: {err}", file=sys.stderr)
        return 1
    print(learn.report(result))
    if args.write:
        Path(args.write).write_text(result["yaml"])
        print(f"\nThe policy is in {args.write}.")
    return 0


def _score_policies(args: argparse.Namespace) -> int:
    from switchyard_gateway.config import load_config

    from . import scoring

    missing = _missing_comparisons(args.run_id)
    if missing:
        print(f"No comparison {missing}: start one with compare-run.", file=sys.stderr)
        return 1
    try:
        config = load_config(Path(args.config))
        costs = _read_costs(args.recorded_costs)
        result = scoring.score_comparison(
            activities.results_root(),
            args.run_id,
            config,
            route=args.route,
            policies=args.policy,
            recorded_as=args.recorded_as,
            disputes=args.disputes,
            recorded_costs=costs,
        )
    except (OSError, ValueError, KeyError) as err:
        print(f"Cannot score: {err}", file=sys.stderr)
        return 1
    print(scoring.report(result))
    return 0


def _baseline(run_id: str) -> int:
    try:
        saved = save_baseline(activities.results_root(), activities.run_dir(run_id))
    except GateError as err:
        print(f"Cannot keep {run_id} as a baseline: {err}.", file=sys.stderr)
        return 1
    print(f"Run {run_id} is now the baseline for its suite and grader: {saved}")
    return 0


def _baseline_rows(given: str | None, run_rows: list[dict]) -> list[dict] | None:
    """The baseline named by --baseline (a run id or a results file), or else the one kept
    for the run's suite and grader."""
    if given:
        for path in (activities.run_dir(given) / "results.parquet", Path(given)):
            if path.is_file():
                return read_rows(path)
        return None
    suite, grader = run_rows[0]["suite"], run_rows[0]["grader"]
    path = baseline_path(activities.results_root(), suite, grader)
    return read_rows(path) if path.exists() else None


def _gate(args: argparse.Namespace) -> int:
    results = activities.run_dir(args.run_id) / "results.parquet"
    if not results.exists():
        print(
            f"No results at {results}: the run has not finished, or is elsewhere.", file=sys.stderr
        )
        return 2
    rows = read_rows(results)
    baseline = _baseline_rows(args.baseline, rows) if rows else None
    if baseline is None:
        where = args.baseline or "kept for this suite; keep one with `switchyard-evals baseline`"
        print(f"No baseline found ({where}).", file=sys.stderr)
        return 2
    limits = Limits(
        max_drop=args.max_drop,
        max_failure_rise=args.max_failure_rise,
        max_cost_rise=args.max_cost_rise,
        min_items=args.min_items,
    )
    models = [m.strip() for m in args.models.split(",") if m.strip()] if args.models else None
    try:
        result = compare(baseline, rows, limits, models)
    except GateError as err:
        print(f"Cannot gate {args.run_id}: {err}.", file=sys.stderr)
        return 2
    (activities.run_dir(args.run_id) / "gate.json").write_text(json.dumps(result, indent=2) + "\n")
    print(gate_report(result))
    return EXIT_CODES[result["verdict"]]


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
    run.add_argument(
        "--batch",
        action="store_true",
        help="judge through the provider's batch API: half the price, done within hours",
    )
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
    grade.add_argument(
        "--disputed", action="store_true", help="only the answers two judges disagree on"
    )
    grade.add_argument("--runs", help="with --disputed: two judge runs; by default the newest")
    agree = commands.add_parser("agreement", help="a judge's scores beside your grades")
    agree.add_argument("run", help="a judge-graded run, or a suite for its newest such run")
    agree.add_argument("--grades", help="JSON Lines; by default the suite's own grades")
    agree.add_argument("--model", default="recorded", help="whose answers to compare")
    two = commands.add_parser("panel", help="two judges, and your grades where they disagree")
    two.add_argument("suite")
    two.add_argument("--runs", help="two judge-graded runs; by default the newest of each judge")
    two.add_argument("--grades", help="JSON Lines; by default the suite's own grades")
    vs = commands.add_parser("compare-run", help="models answer once; both judges grade all")
    vs.add_argument("suite", help="a .parquet or .jsonl suite, such as Ensemble's samples")
    vs.add_argument("--models", required=True, help="comma-separated, as the gateway names them")
    vs.add_argument("--judges", default=",".join(comparing.JUDGES), help="two judge models")
    vs.add_argument("--cap", type=float, default=12.0, help="the most each judge run may spend")
    vs.add_argument(
        "--answer-cap", type=float, default=20.0, help="the most the answers may cost, in all"
    )
    vs.add_argument(
        "--concurrency", type=int, default=2, help="answers asked at once, across all models"
    )
    vs.add_argument("--batch", action="store_true", help="judge in batches, at half the price")
    vs.add_argument("--run-id", help="a comparison to pick up again")
    side = commands.add_parser("compare", help="a comparison's models side by side")
    side.add_argument("run_id")
    side.add_argument("--disputes", choices=DISPUTE_RULES, default="you", help=DISPUTES_HELP)
    pol = commands.add_parser("score-policies", help="what routing policies would have done")
    pol.add_argument("run_id", help="a comparison's run")
    pol.add_argument("--config", required=True, help="the gateway's routing config (YAML)")
    pol.add_argument("--route", default="ensemble", help="the route the policies would serve")
    pol.add_argument("--policy", action="append", help="a policy to score; by default every one")
    pol.add_argument("--recorded-as", help="the model the suite's recorded answers came from")
    pol.add_argument("--disputes", choices=DISPUTE_RULES, default="you", help=DISPUTES_HELP)
    pol.add_argument(
        "--recorded-costs", help="JSON lines of request_id and cost_usd: what each request cost"
    )
    fit = commands.add_parser("learn-policy", help="fit a routing policy to graded comparisons")
    fit.add_argument("run_id", help="comparisons of one suite, comma-separated")
    fit.add_argument("--config", required=True, help="the gateway's routing config (YAML)")
    fit.add_argument("--route", default="ensemble", help="the route the policy would serve")
    fit.add_argument("--name", default="learned", help="the policy's name in the config")
    fit.add_argument(
        "--tolerance",
        type=float,
        default=0.05,
        help="how far below the best pass rate a cheaper model may be for a role (default 0.05)",
    )
    fit.add_argument("--models", help="the models it may pick from, comma-separated; default all")
    fit.add_argument("--disputes", choices=DISPUTE_RULES, default="you", help=DISPUTES_HELP)
    fit.add_argument("--recorded-costs", help="JSON lines of request_id and cost_usd")
    fit.add_argument("--write", help="a file to write the policy to, as config YAML")
    keep = commands.add_parser("baseline", help="keep a finished run as its suite's baseline")
    keep.add_argument("run_id")
    gate = commands.add_parser("gate", help="fail if a run does worse than the baseline")
    gate.add_argument("run_id")
    gate.add_argument("--baseline", help="a run id or results file; by default the one kept")
    gate.add_argument("--models", help="comma-separated; by default every model in the baseline")
    gate.add_argument("--max-drop", type=float, default=0.05, help="the largest fall in score")
    gate.add_argument("--max-failure-rise", type=float, default=0.05)
    gate.add_argument("--max-cost-rise", type=float, help="such as 0.2 for 20%%; off by default")
    gate.add_argument("--min-items", type=int, default=10)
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
    if args.command == "panel":
        return _panel(args)
    if args.command == "compare-run":
        args.suite = os.path.abspath(args.suite)
        return asyncio.run(_compare_run(args))
    if args.command == "compare":
        return _compare(args.run_id, args.disputes)
    if args.command == "score-policies":
        return _score_policies(args)
    if args.command == "learn-policy":
        return _learn_policy(args)
    if args.command == "baseline":
        return _baseline(args.run_id)
    if args.command == "gate":
        return _gate(args)
    return _report(args.run_id)


if __name__ == "__main__":
    sys.exit(main())
