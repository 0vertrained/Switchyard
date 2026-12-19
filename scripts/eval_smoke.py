"""Smoke-test the eval engine against a running gateway, for CI and for a quick look.

    uv run python scripts/eval_smoke.py [--gateway http://localhost:8080] [--model default]

It starts a throwaway Temporal dev server and a worker in this process, makes a gateway key
for the model, runs the smoke suite through the gateway, and checks that every item was
answered, that results.parquet holds a row for each, and that the gateway's ledger counted
the run under its session. Against the Compose stack's fake providers the answers are
nonsense and score 0: this checks the machinery, not a model.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from pathlib import Path

import httpx
import pyarrow.parquet as pq
from temporalio.testing import WorkflowEnvironment

ROOT = Path(__file__).resolve().parent.parent


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--gateway", default="http://localhost:8080")
    parser.add_argument(
        "--admin-token", default=os.environ.get("SWITCHYARD_ADMIN_TOKEN", "local-admin-token")
    )
    parser.add_argument("--model", default="default")
    args = parser.parse_args()

    admin = httpx.AsyncClient(
        base_url=args.gateway, headers={"Authorization": f"Bearer {args.admin_token}"}
    )
    made = (
        await admin.post(
            "/admin/keys",
            json={
                "name": "eval-smoke",
                "team": "evals",
                "allowed_models": [args.model],
                "daily_budget_usd": 1,
            },
        )
    ).json()
    os.environ["SWITCHYARD_EVALS_URL"] = f"{args.gateway}/v1"
    os.environ["SWITCHYARD_EVALS_KEY"] = made["api_key"]
    os.environ["SWITCHYARD_EVALS_RESULTS"] = tempfile.mkdtemp(prefix="eval-smoke-")

    from switchyard_evals.cli import make_worker
    from switchyard_evals.report import table
    from switchyard_evals.shapes import RunSpec
    from switchyard_evals.workflows import EvalRun

    failures = []
    async with await WorkflowEnvironment.start_local() as env, make_worker(env.client):
        spec = RunSpec(
            "smoke-ci", str(ROOT / "evals/suites/smoke.jsonl"), [args.model], cap_usd=0.5
        )
        summary = await env.client.execute_workflow(
            EvalRun.run, spec, id=spec.run_id, task_queue="switchyard-evals"
        )
    print(table(summary))

    model = summary["models"][0]
    if model["answered"] != 20:
        failures.append(f"{model['answered']} of 20 items were answered")
    rows = pq.read_table(
        Path(os.environ["SWITCHYARD_EVALS_RESULTS"]) / "smoke-ci" / "results.parquet"
    )
    if rows.num_rows != 20:
        failures.append(f"results.parquet has {rows.num_rows} rows, not 20")
    await admin.post("/admin/flush")
    session = (await admin.get("/admin/ledger/sessions/eval:smoke-ci")).json()
    if session.get("totals", {}).get("requests") != 20:
        failures.append(
            f"the ledger has {session.get('totals', {}).get('requests')} requests for the run"
        )
    await admin.post(f"/admin/keys/{made['key']['key_id']}/revoke")
    await admin.aclose()

    for failure in failures:
        print(f"FAIL {failure}")
    print("The eval smoke test passed." if not failures else "The eval smoke test failed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
