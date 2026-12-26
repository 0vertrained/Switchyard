# Objectives, error budgets and alerts (Phase 6)

What the gateway promises its callers, how much it may miss by in a month, and what tells you when it is
missing by too much. The rules are in [`deploy/local/slo-rules.yml`](../deploy/local/slo-rules.yml), the
tests that say what fires when are beside them, and ADR 0012 says why they are these.

## The two objectives

| Objective | Counted from | Target over 30 days | Error budget |
|---|---|---|---|
| Requests answered | `switchyard_sli_requests_total` | 99.5% | 0.5% of requests may fail |
| The gateway's own time | `switchyard_gateway_overhead_seconds` | 99% of answers with 50 ms or less | 1% may take longer |

- **A request counts as failed** when the gateway or a provider failed it: a 5xx, or a stream cut short
  after it began. A client's own error (a 4xx, such as a malformed request) and a client that went
  away count neither way. Neither do refusals before a provider is tried: a wrong key, a model the key
  may not use, a rate limit or a spent budget. Those are the caller's limits doing their job.
- **The gateway's own time** is a request's total time less the time spent waiting on providers and in
  retry backoff: what the gateway adds. A provider's own speed is not in it.
- **The budget is what may fail before the objective is missed.** On the Switchyard objectives
  dashboard, "budget left" is 100% at the start of a quiet month and 0% when the month's allowance is
  used up.

## Alerts

| Alert | Fires when | Severity |
|---|---|---|
| `GatewayDown` | Prometheus cannot reach the gateway for 2 minutes | page |
| `AvailabilityBudgetBurningFast` | Over 7.2% of requests failed in the last hour, and in the last 5 minutes: a month's budget gone in two days | page |
| `AvailabilityBudgetBurningSlowly` | Over 3% failed in the last 6 hours, and in the last 30 minutes: a month's budget gone in five days | ticket |
| `GatewayOverheadSlow` | Over 6% of answers in 6 hours took the gateway more than 50 ms | ticket |
| `ProviderCircuitOpen` | The gateway has been skipping a provider for 10 minutes | ticket |
| `RouteFallingBack` | Over a fifth of a route's requests in 30 minutes went past its first target | ticket |
| `KeyBudgetSpent` | A key's requests are being refused for its daily budget | ticket |
| `LedgerDroppingRecords` | Request records are being dropped, so spend goes unrecorded | page |
| `KeyStoreUnreachable` | The gateway has been serving keys from its cache for 5 minutes | ticket |
| `CanarySwitchedOff` | A canary's guard switched it off (docs/router.md) | info |

- **The two budget alerts are burn rates,** as Google's SRE workbook sets them out. One looks at a long
  window, so a short spike does not fire it, and one at a short window, so it stops soon after the
  failures do.
- **Each also needs enough requests to mean something:** 20 in the hour, or 50 in the six hours. This
  gateway can go hours between calls, and one failure in a quiet hour is not an outage.
- **`RouteFallingBack` and `ProviderCircuitOpen` say what the budget alerts do not.** On Ensemble's route,
  a failing first provider costs no answers, since the backup answers, but it changes who answers.
  Claude Haiku first, DeepSeek V4.1 Flash on Ollama Cloud behind it (docs/ensemble.md).
- **`KeyBudgetSpent` matters most for Ensemble:** when its key's $5 a day is spent, Ensemble's calls
  stop until midnight UTC.

Severity says how soon to look: page now, ticket today, info when convenient.

## Seeing them

```bash
bash ~/Switchyard/deploy/mac/alerts.sh
```

It lists any alert firing or about to, with what to do, and where the objectives stand over the last 30
days. It exits 1 while something fires. `deploy/mac/check.sh` runs it last. To have macOS show a
notification for each alert firing, add `--notify`. Nothing sends alerts anywhere on its own.

Grafana's Switchyard objectives dashboard, at http://localhost:3000, shows the same:
- both objectives, and the budget left for each
- the burn rate over the last hour and six hours
- what the alerts watch, and the alerts firing now

Prometheus keeps 35 days of metrics on its own volume, so a month's window is whole and survives a
restart. A month's objectives read low or empty until the stack has been up for one.

## Checking the rules

```bash
docker run --rm -v "$PWD/deploy/local:/c" --entrypoint promtool prom/prometheus:v3.17.0 test rules /c/slo-rules.test.yml
```

`slo-rules.test.yml` feeds the rules made-up metrics and says what must fire. A failure rate that burns
the budget pages, the same rate in a quiet hour does not, failures within the budget leave 80% of it,
a route falling back, a spent key, a skipped provider and a gateway gone each fire. CI runs it, and
checks that the dashboards in the repository are what `deploy/local/grafana/dashboard.py` writes.

## On GKE

`deploy/gke/k8s/slo-rules.yaml` holds the same objectives and alerts for Google's managed Prometheus. It is
generated from `slo-rules.yml`, and CI runs the tests above against it. It was deployed with Switchyard on
GKE on December 21, 2026, for about an hour ([gke.md](gke.md)). What the rules computed there was not saved.

## Still to come

- Sending alerts somewhere that does not need this Mac awake. On GKE they go to a managed
  Alertmanager, which still needs a receiver.
