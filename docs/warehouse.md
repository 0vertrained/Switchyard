# The warehouse

Phase 4 puts what Switchyard records into one place you can query: every request the gateway admitted,
every eval run's results, and your hand grades. dbt models them into tables for spend, latency, provider
health and Ensemble's sessions, and into the table the learned router (Phase 5) will learn from: requests
from real traffic with a settled grade beside what they cost.

The same models run on two warehouses. On one machine they run on DuckDB, a single file, with nothing to
set up and nothing sent anywhere. For a shared deployment they run on BigQuery. The loader and the
models are the same for both; only where they write changes. Why it is built this way is in
[ADR 0009](adr/0009-warehouse-on-duckdb-and-bigquery.md).

## Running it on the Mac

```bash
bash ~/Switchyard/deploy/mac/warehouse.sh             # load what is new, build and test the models
bash ~/Switchyard/deploy/mac/warehouse.sh report      # spend, tasks, eval runs and graded traffic
bash ~/Switchyard/deploy/mac/warehouse.sh reconcile   # check the warehouse against the ledger
bash ~/Switchyard/deploy/mac/warehouse.sh sql "SELECT * FROM switchyard_marts.sessions ORDER BY cost_usd DESC"
```

Each run loads only what is new and rebuilds the models, in a few seconds. The warehouse is
`data/warehouse/switchyard.duckdb`. Any DuckDB client can open it, such as the `duckdb` command line or a
notebook, as long as nothing else has it open at the time. The `sql` command opens it read-only.

The loader reads the gateway's request logs (the `request-logs` volume) and `data/evals`, both mounted
read-only, so the warehouse never changes what it reads. Anywhere else, `make warehouse` does the same
against the Compose stack.

To keep it current without asking, load and build it every hour, in the stack:

```bash
bash ~/Switchyard/deploy/mac/warehouse.sh schedule     # and unschedule to stop
```

The `warehouse-scheduler` service runs `switchyard-warehouse run --every 3600`, comes back when the stack
restarts, and logs one line a run (`docker compose logs warehouse-scheduler`). A run that fails is
reported and the next one tried. DuckDB lets one process at a time have the file open, so a `sql` or
`report` that comes during a run waits for it, for up to three minutes, rather than failing.

## What is in it

Three layers, named for the dataset they live in:

| Layer | Tables | What they hold |
|---|---|---|
| `switchyard_raw` | `requests`, `eval_results`, `eval_runs`, `grades` | What the loader wrote, file by file. Each row records the file it came from and when it was loaded. |
| `switchyard_staging` | `stg_requests`, `stg_eval_results`, `stg_eval_runs`, `stg_grades` | Views that clean it: one row per request, your latest grade per answer. |
| `switchyard_marts` | the tables below | What to query. |

The marts:

| Table | One row per | Use it for |
|---|---|---|
| `fct_requests` | request | Everything the ledger knows about a request, with `day`, `billed`, `batched` and `fell_back` worked out. Partitioned by day and clustered by task and model on BigQuery. |
| `daily_spend` | day, key, model | Spend and the tokens providers billed. |
| `task_daily` | day, task | Cost, errors, fallbacks and p50/p95 latency per task, such as each of Ensemble's agent roles. |
| `provider_health` | day, provider, model | Error rate, timeouts, answers that came after a fallback, p50/p95 latency and time to first token. |
| `sessions` | session | How long each session (an Ensemble run) took, what it cost and how many tasks and models it used. |
| `eval_model_scores` | eval run, model | Each model's score, pass rate and cost in each run, as the run's own summary computes them. |
| `request_grades` | grade of a sampled request | Each judge's latest score of a request's recorded answer, and your latest hand grade. A comparison's replays, other models' answers to the same prompts, are left out. |
| `graded_requests` | sampled request | A settled grade beside the request's cost, latency, task and model. |
| `quality_by_task_model` | task, model | Mean score, pass rate and cost per answer over graded traffic: the table a router reads. |
| `shadow_picks` | day, route, policy, plan, pick | What a route's shadow policy picked against what the route planned, how many requests, and what each would cost (docs/router.md). |
| `canary_arms` | day, route, arm | Each canary arm's failures, fallbacks, p50/p95 latency and cost a request, beside the rest of its route. |

A grade is settled the way `evals.sh panel` settles it. Where two judges agree (less than two points
apart and on the same side of the pass line), it is their mean. Where they disagree, it is your hand
grade. Otherwise it is not settled yet. On this Mac, `graded_requests` gives the same result as the panel
over Ensemble's 142 sampled answers: 22 disputed, a score of 0.830, and 88% passing.

Latency figures leave out cache hits and batched requests. A batch's latency is how long the batch took,
not how fast the model answered.

### What is not in it

No prompt or answer text, in any table. The request log never had any. An eval run's results do hold
each answer, its reference and the judge's reasons, and a hand grade can hold a note: the loader drops
those columns before anything is written, and a test checks that none of their text reaches the
warehouse. The opt-in content samples (ADR 0006) stay in Postgres, where they are deleted after 30 days.
The warehouse holds the grades of sampled requests, not their content.

## How loading works

- **Request logs** are loaded once per file. The gateway writes each file once, under a temporary name it
  then renames, and never changes it. Every row records the file it came from, so a file already in the
  table is skipped. Those rows are the only record of what is loaded, so there is no separate list to
  fall out of step with them. Older files without the `session` or `batch_id` columns load with those
  columns empty.
- **Eval runs** are loaded once finished, when both `results.parquet` and `summary.json` exist. A run done
  again under the same id is loaded again in its place: the loader keeps a hash of the two files.
- **Hand grades** are loaded again whenever a suite's grades file changes. The newest line for an answer
  counts, even when it is a skip, just as the eval engine reads them.
- A request can appear twice in the raw table if the gateway wrote it twice. `stg_requests` keeps one copy.
- On DuckDB each change is one transaction. On BigQuery a run's marker row is written last, so a load cut
  short is done over on the next run.

## Checking it against the ledger

`reconcile` compares the warehouse with the gateway's Postgres ledger, day by day: how many requests and
what they cost. They are written side by side for every request, so they should match. When they don't,
it lists some of the request ids found on only one side.

The gateway writes its log a minute at a time, so `reconcile` leaves out requests from the last five
minutes before the last load. A gateway that stops without flushing loses up to that minute from the log
but not from the ledger. `reconcile` is how you would notice.

On this Mac, on 20 December 2026: 686 requests over three days, $17.4585, the same in both on every day.
CI runs the same check on every push, after the failure drills and an eval run on the Compose stack.

## dbt's own tests

`warehouse.sh` runs `dbt build`, which tests each model as it builds it. The tests check that requests
and graded requests are unique, that outcomes and statuses are values the gateway writes, and that scores
are in range. They also check that the daily rollup holds every cent the requests do, and that nothing a
provider did not bill has a cost. A failed test stops the run and names the test.

Other dbt commands go through the same script: `warehouse.sh build --select daily_spend+` rebuilds one
model and those that depend on it.

## BigQuery

The BigQuery target ran against a real project on December 21, 2026, from two places:

- **From the Mac,** on its own traffic: 3,363 of the 3,364 requests in the ledger, over four days, and the
  eval runs ([the output](results/phase-4/bigquery-20261221.txt)). `reconcile` found the missing one. Docker
  had stopped the gateway before it could write its last request logs; Compose now gives it 45 seconds.
- **From GKE,** on the drills' traffic: 86,654 requests from 57 files. `reconcile` found the same number of
  requests and the same cost in the ledger ([the output](results/phase-6/bigquery-2026-12-21.txt)).

In both runs dbt built all 15 models and passed all 23 tests ([phase-6-results.md](phase-6-results.md)). CI
checks the parts that need no Google Cloud project: the loader against a stand-in for Google's client, and
every model compiled for BigQuery, with a made-up key and without connecting.

To set it up, you need:

1. A Google Cloud project with the BigQuery API enabled. BigQuery's free tier covers this scale: the first
   10 GB stored and 1 TB queried each month cost nothing, and load jobs are always free.
2. A service account for the loader with the BigQuery Data Editor and BigQuery Job User roles on that
   project, and a key for it in a file kept out of the repository. Alternatively, use your own
   credentials from `gcloud auth application-default login`.
3. In `.env`: `SWITCHYARD_WAREHOUSE_TARGET=bigquery`, `SWITCHYARD_BQ_PROJECT=<project id>`, and
   `SWITCHYARD_BQ_LOCATION` if the datasets should live somewhere other than the US.
4. The key mounted for the warehouse service, in a Compose override file of your own:

   ```yaml
   services:
     warehouse:
       environment:
         GOOGLE_APPLICATION_CREDENTIALS: /run/secrets/bigquery.json
       volumes: ["/path/to/key.json:/run/secrets/bigquery.json:ro"]
   ```

The image then builds with Google's client libraries in it, and the loader creates the datasets
`switchyard_raw`, `switchyard_staging` and `switchyard_marts`. Every dbt query has a 10 GB billing limit,
and the request table is partitioned by day. The first time, check that `reconcile` agrees and that
`report` shows what it shows on DuckDB.

On GKE, `deploy/gke/deploy.sh bigquery` does the same with Workload Identity instead of a key file,
loading the request logs the gateway's replicas wrote to a bucket ([gke.md](gke.md)).
