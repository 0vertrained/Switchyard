# 2. Keep the ledger in PostgreSQL and the request log in Parquet

Status: accepted, December 2026

## Context

Every request needs a durable record: who called, which route and model answered, the
tokens and cost, latency, fallbacks, outcome. Two readers need it. Budgets need today's
spend per key within seconds. The warehouse (Phase 4) needs every record, cheaply, in a
columnar format it can load in bulk.

## Decision

Write each record twice, both off the request path:

- **PostgreSQL `requests` table**, in batches every second, idempotent on `request_id`.
  It feeds budget refreshes, the admin spend summary and the drill's reconciliation.
- **Parquet files**, every 60 seconds, partitioned `date=YYYY-MM-DD/hour=HH`, one file
  per replica per flush. BigQuery loads these directly in Phase 4.

Neither holds prompt or response text. Prompts appear only as a keyed hash
(`SWITCHYARD_PROMPT_HASH_KEY`), which lets analysis find repeated prompts without anyone
being able to confirm a guessed prompt.

## Consequences

- A request can be answered and its record lost if a replica dies within a second of
  answering. Acceptable for cost accounting at this scale; the alternative is a
  synchronous write on every request.
- If PostgreSQL is down, records wait in memory (bounded at 200,000, then the oldest
  are dropped and counted in `switchyard_ledger_dropped_total`) and the Parquet files
  still get every record.
- Retried batches cannot double count, because inserts skip existing `request_id`s.
