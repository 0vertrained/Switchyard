# 7. Run evaluations as Temporal workflows, through the gateway

Status: accepted, December 2026

## Context

An eval run makes hundreds or thousands of paid model calls and can take an hour. Workers restart, laptops
sleep, and providers rate-limit. A run that starts over after a crash pays again for everything it had
done; a run with no cap can spend far more than meant.

## Decision

- Each run is a Temporal workflow. Its calls are activities with retries and backoff, so a run survives a
  worker that dies, and Temporal does not repeat a call whose result it recorded.
- Each answer is also written to the run's folder as soon as it is paid for, and read back before any
  call is made. That covers the one gap Temporal leaves: a call paid for whose result never reached it.
- Calls heartbeat while they wait, so a dead worker's calls move to another within 30 seconds rather than
  at their 15-minute timeout.
- The workflow starts a new call only while the run has spent less than its cap. The eval engine's gateway
  key has a daily budget too, which the gateway enforces whatever the engine does.
- Every call goes through the gateway, not straight to providers, so eval spend is in the ledger by run
  and suite, and the engine needs one key, not one per provider.
- Answers stay out of Temporal's history: activities return counts and costs, and the text stays in the
  run's folder. A big suite does not hit Temporal's payload and history limits.

## Consequences

- A local run needs a Temporal server. Compose starts the dev server with SQLite, which is enough for one
  machine; a shared deployment would use Temporal with Postgres (Phase 5, on Kubernetes).
- The cap can be overshot by what is in flight, at most the concurrency times one call's cost.
- Provider batch APIs, which halve cost but answer within hours, do not fit a call-per-activity run as is.
  They came as a second kind of activity that sends a run's judgments as batches, with the workflow
  checking on them on a timer (ADR 0008).
