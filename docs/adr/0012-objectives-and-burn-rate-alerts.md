# 12. Two objectives, with burn-rate alerts that need enough requests

Status: accepted, December 2026

## Context

Phase 6 asks for SLOs and error budgets. The gateway runs on one Mac, in front of Ensemble, which calls
it a few hundred times on a busy day and not at all on others. It already exports Prometheus metrics,
and Prometheus and Grafana run beside it. There is no Alertmanager, and nothing that would deliver an
alert anywhere but this Mac.

The existing request counter has a route, provider, model and outcome, but no status, so a failure the
gateway or a provider caused cannot be told from a client's malformed request.

## Decision

- **Availability is counted by a counter of its own,** `switchyard_sli_requests_total{route, result}`.
  A request is good when answered, and bad when it failed with a 5xx or its stream broke after it
  began. A client's own error, a cancel, and every refusal before a provider is tried count neither
  way. Those are the caller's mistakes or limits, not the gateway failing.
- **Two objectives over 30 days:**
  - 99.5% of requests answered
  - 99% of answers with 50 ms or less of the gateway's own overhead

  The first is what a caller feels. The second is the part of latency the gateway controls, since a
  provider's speed is not the gateway's to promise.
- **Budget alerts are multi-window burn rates,** after Google's SRE workbook. Fast (14.4 times the
  sustainable rate, over an hour and five minutes) pages. Slow (6 times, over six hours and thirty
  minutes) makes a ticket.
- **Each budget alert also needs a minimum number of requests** in its long window: 20 in the hour, 50
  in the six hours. At this traffic, one failure among three requests would otherwise burn at 66 times
  the sustainable rate and page.
- **Alerts for what the budget cannot see:** a provider skipped by its breaker, a route answering from
  its backup, a key out of budget, ledger records dropped, the key store unreachable, a canary switched
  off. Ensemble's fallback means a provider outage costs no answers, so only these say it happened.
- **Locally, alerts are shown, not sent:** in Prometheus, on a Grafana dashboard, and by
  `deploy/mac/alerts.sh`, which `check.sh` runs and which can raise macOS notifications. Delivery that
  does not depend on this Mac comes with GKE.
- **Prometheus keeps 35 days on a named volume.** Before this, it kept 7 days in the container, lost
  whenever the container was made again.
- **The rules are tested with promtool in CI.** The dashboards are generated, and CI checks the
  generated files are the ones committed.

## Consequences

- With few requests, the budget alerts stay quiet through a short burst of failures, which only the
  slow alert or `RouteFallingBack` may catch. That is the price of not paging on single failures.
- The 30-day numbers read empty until the stack has a month of history, and restart from nothing if
  the Prometheus volume is deleted.
- The availability counter is new, so its history starts on December 21, 2026. The ledger and warehouse
  keep every request's status from before, if a longer view is wanted.
