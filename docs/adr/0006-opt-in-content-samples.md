# 6. Keep content only by opt-in, redacted, for 30 days

Status: accepted, December 2026

## Context

The eval engine (Phase 3) grades real traffic as well as public suites: Ensemble's agent steps are judged by
an LLM judge, checked against 100 items graded by hand. Those items have to come from somewhere, and until
Phase 2 the gateway kept no prompt or response text at all. Prompts are the most sensitive data it touches:
Ensemble's carry its owner's code, and another app's could carry anything.

## Decision

- A key keeps content only if it opts in, with a `sample_rate` from 0 to 1. The default is 0.
- A key marked `sensitive` can never keep content; the admin API refuses to turn it on for one.
- Only successful requests are kept: the request's messages as JSON, and the answer. Cache hits are not.
- Common identifiers are masked before anything is stored, whatever the key's `redact` setting.
- Samples live in their own PostgreSQL table, never in the Parquet request logs, are deleted after 30 days
  by an hourly purge, and are read only through the admin API. A key's samples can be deleted at once, and
  that is written to the audit log.
- Whether a request is kept is decided from its random request id, so the share is even and a request is
  never half kept.

## Consequences

- Real agent traffic starts building an evaluation set as soon as it flows, which is why this ships with
  Ensemble's traffic rather than with the eval engine.
- The masking is regular expressions, not a PII detector. That is acceptable for an owner's own traffic in
  their own database. Before a sample reaches a judge, or anyone else's traffic is kept, Presidio runs
  (Phase 3). Samples stay in Postgres: the warehouse holds their grades, not their content (ADR 0009).
- Samples are large. They are queued apart from the ledger, at most 2,000 at a time, so an outage of the
  database drops samples before it drops the ledger records that budgets depend on.
