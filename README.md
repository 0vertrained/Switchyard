# Switchyard

An open-source LLM gateway, built to learn which model each request needs and to prove it with
evaluations rather than guesses.

Teams call models through one OpenAI-compatible endpoint. Switchyard handles what every team ends up
rebuilding: keys, rate limits, budgets, retries, fallback, a cost ledger and traces. It also records
what each request was for and what it cost. On top of that sit:
- an eval engine that grades models on samples of real traffic
- a warehouse that keeps every number reconciled with the ledger
- a routing policy engine that runs new policies in shadow, then as guarded canaries
- a deployment on GKE from Terraform, with objectives and burn-rate alerts

It was built in eight phases, all done, and ran in front of a real workload:
[Ensemble](https://github.com/0vertrained/Ensemble), an agent team that writes and reviews code.

## Results at a glance

The full account is in **[docs/results.md](docs/results.md)**.

- **Reliable and light.**
  - In failure drills of up to 100 requests a second, a provider outage failed over with no client
    errors.
  - The ledger matched the providers' own counts to the request and the token, in every drill.
  - On GKE, one replica of half a vCPU added about 1 ms at p95, and carried about 100 requests a
    second before its own time neared 50 ms. Capacity grew with replicas.
- **Measured on real traffic, the cheap model was the wrong one.** On 142 of Ensemble's own prompts,
  each graded by two judges and a person:
  - Ollama Cloud's Gemma 4 31B, Ensemble's default, passed 43–45%
  - Claude Haiku 5.5 passed 91–94%, for a third of a cent a call

  Ensemble now goes to Haiku first.
- **A learned router did not beat the best single model here, and was not shipped.** A perfect router
  would pass every prompt for 10% more than Haiku alone. But nothing the gateway knows before
  sending a request says which prompts a cheaper model gets right.
- **One consumer GPU did not pay its way.** It was slower than the cloud, and no cheaper a token.
- **Eight faults were found and fixed along the way,** all but one by running the system on real
  traffic and infrastructure rather than by its tests. Among them: comparisons that cut models'
  answers off at a judge's length, and a Kubernetes probe that restarted a busy gateway. Also, a
  ledger record lost on restart, which the warehouse's reconcile caught on BigQuery.

## What it does

- **One API for every provider.** `POST /v1/chat/completions`, streaming and not,
  in OpenAI's format. Adapters cover any OpenAI-compatible API (OpenAI, OpenRouter,
  vLLM, Ollama) and Anthropic's Messages API, translated both ways.
- **Routes with fallback.** A route is an ordered list of provider/model targets.
  Retries happen only before the first streamed token, with jittered backoff; then the
  next target takes over. Timeouts fall back at once instead of retrying.
- **Circuit breakers per provider.** After repeated failures a provider is skipped for
  a cooldown, then probed with a single trial request.
- **Keys, limits and budgets.** Hashed API keys (shown once), a model allowlist per
  key, requests-per-minute limits shared across replicas, and daily spend budgets.
  Every callable model must have a price, so budgets cannot be dodged.
- **A cost ledger.** Every billed request is written to PostgreSQL in 1-second batches
  and to Parquet files (by date and hour) for the warehouse. No prompt or response text
  is stored anywhere; prompts are recorded only as a keyed hash.
- **Observability.** Prometheus metrics with low-cardinality labels, OpenTelemetry
  traces with one span per upstream attempt, and a provisioned Grafana dashboard.
- **Safe defaults.** Fails closed when it cannot check a key, keeps cached keys working
  through a database outage for a grace period, caps request size and concurrency,
  masks emails, phone numbers and similar identifiers for keys that ask for it, and keeps
  an append-only audit log enforced by the database.
- **An account by task and session.** Clients can tag a request with what it is for
  (`X-Switchyard-Task`) and the session it belongs to (`X-Switchyard-Session`), such as an
  agent's role and run. The ledger, the dashboards and the admin API then show cost,
  tokens and latency per task and per session.
- **Batches at half the price.** `POST /v1/batches` sends many requests to Anthropic's batch
  API at once, under the same keys, allowlists and budgets; a batch reserves its worst case
  against the key's budget until its results are counted, once, in the ledger.
- **A warehouse, modelled with dbt.** Spend, latency, provider health and sessions over time, and
  every sampled request with a settled grade beside what it cost, on DuckDB or BigQuery, with no prompt
  or answer text in it. See [docs/warehouse.md](docs/warehouse.md).
- **Samples for evaluation, only by opt-in.** A key can keep a share of its requests'
  content, redacted and deleted after 30 days, for the eval engine to grade. Sensitive
  keys never can.

## Architecture

```mermaid
flowchart LR
    client["Client apps: any OpenAI SDK,<br/>Ensemble's agents"] -->|"/v1/chat/completions<br/>+ task and session tags"| auth

    subgraph gateway["Gateway (FastAPI, one process per replica)"]
        auth["Key check<br/>cached, fails closed"] --> admit["Rate limit<br/>daily budget"]
        admit --> route["Route, with policies<br/>in shadow or as a guarded canary"]
        route --> attempt["Retries, fallback<br/>circuit breakers"]
    end

    attempt --> pa["Anthropic"]
    attempt --> pb["Ollama Cloud,<br/>OpenAI-compatible APIs"]
    gateway -->|"batched every 1 s"| pg[("PostgreSQL<br/>keys, ledger, audit,<br/>opt-in samples")]
    gateway -->|"every 60 s"| parquet[["Parquet request logs"]]
    prometheus["Prometheus<br/>objectives, burn-rate alerts"] -->|"scrape /metrics"| gateway

    subgraph evals["Eval engine (Temporal)"]
        sample["Samples of real calls"] --> answer["Candidate models answer"]
        answer --> judge["Two judges, a person<br/>where they disagree"]
    end
    pg --> sample
    answer -->|"through the gateway"| gateway
    judge --> learn["Learned routing policy,<br/>scored offline"] --> route

    parquet --> wh[("Warehouse: dbt on<br/>DuckDB or BigQuery")]
    judge --> wh
    wh -.->|"reconciled against"| pg
```

The same gateway runs on one Mac in front of Ensemble, and on GKE Autopilot, from Terraform, for
measuring capacity ([docs/gke.md](docs/gke.md)).

Nothing on the request path waits on the database. Keys, rate limits and budgets are
checked in memory and refreshed every few seconds; ledger writes are batched. The
trade-offs are written down in [docs/adr](docs/adr).

## Quick start

You need Docker and [uv](https://docs.astral.sh/uv/).

```bash
make up        # gateway, Postgres, two fake providers, collector, Jaeger, Prometheus, Grafana
make drill     # the Phase 1 failure drill (about a minute)
```

Make a key and send a request:

```bash
curl -s -X POST localhost:8080/admin/keys \
  -H 'Authorization: Bearer local-admin-token' -H 'Content-Type: application/json' \
  -d '{"name": "me", "team": "dev", "rpm": 600, "daily_budget_usd": 5}'
# {"api_key": "sk-sy-....", ...}  (shown once)

curl -s localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-sy-...." -H 'Content-Type: application/json' \
  -d '{"model": "default", "messages": [{"role": "user", "content": "hello"}]}' -i
```

Any OpenAI SDK works by pointing its base URL at `http://localhost:8080/v1` (the tests
run the official Python SDK against the gateway). The
response headers say what happened: `X-Switchyard-Provider`, `-Model`, `-Fallbacks`,
`-Cache`, `-Cost-Usd`, `-Request-Id` and `-Policy-Version`. Add `X-Switchyard-Task` and
`X-Switchyard-Session` headers to see your own traffic by task and by session.

Dashboards: Grafana at <http://localhost:3000>, Jaeger at <http://localhost:16686>,
Prometheus at <http://localhost:9090>. [docs/local-stack.md](docs/local-stack.md) covers
everything else, including breaking the fake providers on purpose.

## Results by phase

| Phase | What was measured | Results |
|---|---|---|
| 1. Gateway | Failure drills: outages, a hanging provider, rate limits, the ledger | [phase-1-results.md](docs/phase-1-results.md) |
| 2. Real workloads | Ensemble's whole team through the gateway, a provider taken down part-way | [ensemble.md](docs/ensemble.md) |
| 3. Eval engine | Two judges against a person; five models on Ensemble's prompts | [phase-3-results.md](docs/phase-3-results.md) |
| 4. Warehouse | dbt on DuckDB and BigQuery, reconciled against the ledger | [warehouse.md](docs/warehouse.md) |
| 5. Learned router | Policies in shadow, as canaries, scored offline, and learned | [router.md](docs/router.md) |
| 6. Infrastructure | Objectives and alerts; a day on GKE Autopilot at 1, 2 and 4 replicas | [phase-6-results.md](docs/phase-6-results.md) |
| 7. Self-hosted tier | Gemma 4 31B on an RTX 3090 over Tailscale | [home-gpu.md](docs/home-gpu.md) |
| 8. Write-up | Cost and quality, across all of it | [results.md](docs/results.md) |

CI runs the Phase 1 failure drill against the Compose stack on every push, along with:
- the gateway, eval and warehouse tests
- the objectives' rule tests
- Terraform validation and the Kubernetes manifests checked against their schemas

## Docs

- [Results](docs/results.md): what all eight phases found, in one place
- [Local stack](docs/local-stack.md): running it, keys, breaking the fake providers, settings
- [Ensemble on Switchyard](docs/ensemble.md): agent traffic tagged by role and run, samples, running it on a Mac for Ensemble's server, the rehearsal
- [Eval engine](docs/evals.md): suites graded across models on Temporal, within a spending cap, and the regression gate
- [Warehouse](docs/warehouse.md): the logs and eval results in DuckDB or BigQuery, modelled with dbt, checked against the ledger
- [A model on your own GPU](docs/home-gpu.md): llama.cpp on a home PC over Tailscale, priced at its electricity
- [Routing policies](docs/router.md): rules run in shadow and as canaries, with a guard that switches a worse canary off
- [Objectives and alerts](docs/slos.md): what the gateway promises, its error budgets, and the alerts that say when they are going
- [GKE Autopilot for a day](docs/gke.md): Terraform, the stack on Kubernetes, the drill at one, two and four replicas, BigQuery, costs and teardown
- [Phase 1 results](docs/phase-1-results.md): the drills, their numbers and what they caught
- [Phase 3 results](docs/phase-3-results.md): two judges against a person, models compared on Ensemble's prompts, and what the first runs got wrong
- [Phase 6 results](docs/phase-6-results.md): the drill on GKE at one, two and four replicas, a probe that turned load into restarts, and BigQuery reconciled to the request
- [Security and privacy](docs/security-and-privacy.md): what is protected today and what is not yet
- [Architecture decisions](docs/adr): why the gateway is built this way

## Repository layout

```
gateway/              the gateway service (Python, FastAPI)
  src/switchyard_gateway/
    service.py        request path: admission, routing, retries, fallback, accounting
    providers/        OpenAI-compatible and Anthropic adapters
    store/            PostgreSQL and in-memory stores, schema
    breaker.py limits.py keycache.py ledger.py requestlog.py telemetry.py admin.py
  tests/              109 tests: units, API end to end, OpenAI SDK, Anthropic, sessions, PostgreSQL
evals/                the eval engine: suites, graders, the Temporal workflow, a CLI
  suites/             smoke.jsonl, twenty questions with one right answer each
  tests/              31 tests, whole runs on a Temporal dev server among them
tools/fake_provider/  an OpenAI-compatible fake that can fail, hang or slow down on cue
config/               routing configs: local, Compose, Ensemble on Ollama Cloud, an example
deploy/local/         collector, Prometheus and Grafana configs for the Compose stack
deploy/mac/           keeps it running on a Mac for Ensemble's server over Tailscale, and checks it
deploy/gke/           Terraform, Kubernetes manifests and a script for a day on GKE Autopilot
scripts/              failure drill and Locust load test
docs/                 architecture decisions, local stack guide, results
```

## Roadmap

| Phase | What | Status |
|---|---|---|
| 1 | Gateway: routing, fallback, limits, budgets, ledger, telemetry | Done |
| 2 | Real workloads through the gateway (Ensemble, an agent harness) | Done |
| 3 | Evaluation engine on Temporal: datasets, judges, regression gates | Done ([results](docs/phase-3-results.md)) |
| 4 | Warehouse: Parquet logs into BigQuery, modelled with dbt | Done: DuckDB hourly on the Mac, BigQuery from the Mac and from GKE, reconciled with the ledger (ADR 0009) |
| 5 | Learned router with shadow mode and canary rollout | Done: built and evaluated; on this traffic the learned policy is the best single model ([findings](docs/router.md)) |
| 6 | Terraform, GKE Autopilot, SLOs and error budgets | Done: objectives and alerts (ADR 0012), a day on GKE Autopilot from Terraform (ADR 0013, [results](docs/phase-6-results.md)) |
| 7 | Self-hosted tier: a model on a home GPU over Tailscale (llama.cpp, ADR 0010) | Done: built, measured and retired ([findings](docs/home-gpu.md)) |
| 8 | Write-up: cost and quality results | Done ([results](docs/results.md)) |

## Development

```bash
make sync      # install
make test      # 130 tests, no database needed (the eval tests start a Temporal dev server)
make test-db   # all 140, including PostgreSQL, against the Compose database
make lint
make test-warehouse  # the warehouse's own tests: loader, dbt models on DuckDB, BigQuery compile
```

## License

MIT
