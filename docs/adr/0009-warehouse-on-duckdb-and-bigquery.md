# 9. One set of dbt models, on DuckDB and on BigQuery

Status: accepted, December 2026

## Context

The gateway writes every request to Parquet, by date and hour, so a warehouse can load it (ADR 0002). The
eval engine writes each run's results to Parquet too, and hand grades go to a JSON Lines file per suite.
The roadmap's Phase 4 is to load all of that into BigQuery and model it with dbt, so that spend, latency
and provider health can be read over months, and so that the learned router (Phase 5) has a table to
learn from: real requests, each with a trusted grade beside what it cost.

Switchyard runs on one Mac today, with a few hundred requests a day. A Google Cloud project is a
dependency it doesn't otherwise need yet. It means an account, billing and credentials to keep, before
the router exists to use the data.

## Decision

- The dbt models are written once and run on two warehouses: DuckDB, a single file on the machine
  running the stack, and BigQuery for a shared deployment. The target is a setting. The two differ in
  one function the models need: an exact percentile on DuckDB, an approximate one on BigQuery. That
  function is a macro with an implementation for each.
- A small loader in Python, not dbt, fills the raw tables. It normalizes every file to one schema, so
  older files that lack newer columns still load. It adds the file a row came from to every row. A
  request-log file is loaded once: one already in the table is skipped. An eval run or a suite's grades
  are loaded again in their place when their files change.
- Only ids, numbers and labels reach the warehouse. The loader drops answers, references, judges'
  reasons and graders' notes before writing anything. The opt-in content samples stay in Postgres,
  where they are deleted after 30 days. This replaces ADR 0006's plan to move them into a restricted
  BigQuery dataset: the router learns from grades and metadata, which the warehouse has, not from text.
- Grades are settled in the warehouse by the same rule as the eval panel, so `graded_requests` and
  `evals.sh panel` give the same answer.
- `reconcile` checks the warehouse against the ledger, day by day, and CI runs it after the failure
  drills. That is the check that the request log and its loader together miss nothing.
- The warehouse is a uv project of its own, with its own lock, apart from the gateway's workspace. dbt
  pins much of what it depends on: adding it to the workspace moved protobuf back a major version for
  the eval worker too.

## Consequences

- The warehouse works on the Mac today with nothing to set up, and moving to BigQuery is a setting, a
  project and a key, not a rewrite.
- The BigQuery path is checked short of a real project: the loader against a stand-in for Google's
  client, and every model compiled for BigQuery. The first load into a real project is still its real
  test.
- Two warehouses means two dialects to keep working. dbt's cross-database macros cover dates and types.
  The rest of the SQL is kept to what both accept, and the compile test catches what isn't.
- DuckDB allows one writer at a time, and a client holding the file open blocks a load. At one machine's
  scale this is fine. It is also the reason a shared deployment uses BigQuery.
- Loading happens when asked (`warehouse.sh`), not on a schedule, for now.
