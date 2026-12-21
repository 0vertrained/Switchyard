# Phase 6 results

Switchyard ran on GKE Autopilot in us-central1 for about an hour on December 21, 2026, created with
Terraform and torn down after ([gke.md](gke.md), ADR 0013). The Phase 1 failure drill ran against 1, 2
and 4 gateway replicas, the warehouse loaded the run into BigQuery, and the objectives and alerts of
[slos.md](slos.md) ran on Google's managed Prometheus. The raw reports are in
[results/phase-6](results/phase-6).

## The setup

| Pod | Requests (and limits) |
|---|---|
| Each gateway replica | 0.5 vCPU, 512 MiB |
| Each fake provider (fake-a, fake-b) | 1 vCPU |
| Postgres | 0.5 vCPU, 1 GiB, 10 GiB disk |
| The drill, one Python process | 1 vCPU, 1 GiB |

The drill is the Phase 1 drill: a burst against a key's rate limit, then steady open-loop traffic
for 40 seconds during which fake-a fails (`error`, 503s) or stops answering (`hang`) from 25% to 65%
of the run, then a check that the ledger matches what each fake says it served. A quarter of requests
stream, 5% are cache hits. It sends each request to the next replica in turn, except where noted.

## What the gateway sustained

| Replicas | Asked for | Delivered | Client errors | Gateway overhead p50 / p95 | All checks |
|---:|---:|---:|---:|---|---|
| 1 | 50/s | 50/s | 0 of 2,000 | 0.5 / 1.0 ms | pass |
| 1 | 100/s | 97/s | 0 of 3,890 | 0.7 / 47.5 ms | pass |
| 1 | 200/s | 90/s | 0 of 3,579 | 0.7 / 44.2 ms | pass |
| 2 | 100/s | 100/s | 0 of 4,000 | 0.6 / 17.1 ms | pass |
| 2 | 200/s | 146/s | 1 of 5,822 (a 504) | 0.7 / 25.5 ms | fail: one error |
| 2 | 400/s | 139/s | 0 of 5,571 | 0.8 / 30.0 ms | pass |
| 4 | 200/s | 200/s | 0 of 8,000 | 0.8 / 6.0 ms | pass |
| 4 | 400/s | 246/s | 0 of 9,843 | 3.6 / 9.2 ms | pass |
| 4 | 800/s | 246/s | 0 of 9,843 | 3.6 / 9.3 ms | pass |
| 4, balanced by connection | 400/s | 173/s | 0 of 6,922 | 5.9 / 10.0 ms | pass |
| 2, fake-a hanging | 200/s | 134/s | 915 of 5,363 (504s) | 0.8 / 49.2 ms | fail |

What it says:

- **A replica of half a vCPU carries about 100 requests a second** before the gateway's own time nears
  the 50 ms objective (`switchyard_gateway_overhead_seconds`, measured inside the gateway, so the load
  generator does not affect it). At 50 a second it adds a millisecond at p95.
- **Capacity grows with replicas.** At 50 a second a replica, two replicas had a p95 overhead of 17 ms,
  and four 6 ms. Four replicas took everything the drill could send, 246 a second, with no error and
  9 ms at p95.
- **The ledger matched the providers exactly in every run,** to the request and the token, failures
  and failovers included.
- **Past about 100 a second a replica, latency is queueing.** Requests waited in the gateway long
  enough to miss fake-a's 2-second first-token budget, so the route fell back to fake-b even before
  the outage began, as it should. When fake-a hung as well, fake-b's answers were also too slow
  for their budget, and 915 requests ran out of targets (504). An overloaded route with a hanging
  provider has nothing left to fall back to. Headroom, or the autoscaler the drill holds still,
  is the answer, not a longer timeout.

Where the numbers stop:

- **The drill is one Python process,** and it, not the gateway, set the ceiling at 246 a second: its
  pod used 972m of its 1,000m in the busiest runs. What four replicas can carry is more than that, and
  was not found. Delivered rates above about 100 a second partly measure the drill.
- **A Kubernetes Service balances connections, not requests.** With the drill holding its connections
  open, one of four replicas got 36% of the requests (2,493 of 6,922) and the drill reached only 173 a
  second. A client that balances by request, as the drill does by default, or a load balancer that
  does, spreads load evenly.
- **`kubectl top` lags by a minute,** so the CPU figures in the `.pods.txt` files are rough.

## What the first sweep found

The first sweep, with the probes as first written, had five drills crash. On one replica at 100 a
second, the gateway was too busy to answer its liveness probe within Kubernetes's default one-second
timeout. After three misses Kubernetes restarted it in the middle of the drill, and the restart
refused the drill's connections. A busy gateway was treated as a dead one, and a slow minute became
an outage.

The fix (10bdd71): readiness waits 3 seconds and takes a busy replica out of the Service, and
liveness restarts one only after a minute of no answer. With it, the same drills ran without a
restart: one replica at 100 and at 200 a second passed every check. The crashed runs are kept as
`*.before-probe-fix.*`. A test now checks the probes' timeouts.

## The warehouse on BigQuery

The loader read the request logs every replica wrote to a Cloud Storage bucket, through the Cloud
Storage FUSE driver, replicas restarted by the faulty probe included:

- 86,654 requests from 57 files, loaded into BigQuery
- dbt built and tested all 38 models and tests there
- the warehouse agreed with the ledger on every request and every cent: 86,654 requests, $2.0864 of
  fake-provider prices

The same loader, run from the Mac against BigQuery with the Mac's real traffic, also passed all 38
([results/phase-4](results/phase-4)). Its reconcile against the Mac's ledger found one request missing
from the request logs, answered just before a gateway restart on December 20. Docker had stopped the
gateway after its default 10 seconds, before uvicorn's 30-second graceful shutdown let it write its last
request logs. Compose now gives it 45 seconds, as Kubernetes already did (10bdd71).

## Cost

The pods requested about $0.16 an hour at rest and $0.30 during four-replica drills, at Autopilot's
list prices ($0.0445 a vCPU-hour, $0.0049 a GiB-hour). The cluster fee ($0.10 an hour) is covered by
GKE's free tier for one cluster, and BigQuery stayed in its free tier. For about an hour and a half,
images and storage included, that is on the order of a dollar; the billing report, which lags by a
day, has the exact figure.

## Reproduce

```bash
deploy/gke/deploy.sh --project PROJECT_ID up
deploy/gke/deploy.sh --project PROJECT_ID drill 2 --rps 100
deploy/gke/deploy.sh --project PROJECT_ID bigquery
deploy/gke/deploy.sh --project PROJECT_ID down
```
