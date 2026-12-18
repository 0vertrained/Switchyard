# Phase 1 results

Phase 1 was done when a load test showed three things: a key over its limit getting
429s, a provider outage failing over with no client errors, and the cost ledger matching
provider usage. All three hold. The raw reports are in [results/phase-1](results/phase-1).

## Method

[`scripts/drill.py`](../scripts/drill.py) runs against a gateway with two fake
providers behind the route `default` (fake-a first, fake-b as fallback):

1. **Rate limit.** A key limited to 60 requests per minute sends 150 requests at once.
2. **Outage under load.** Another key sends steady open-loop traffic (a new request every
   1/rate seconds, whatever happens to earlier ones). A quarter of requests stream, 5%
   repeat one prompt at temperature 0 so the response cache gets hits, and the rest are
   sampled requests. From 25% to 65% of the run, fake-a either answers every request
   with 503 (`error`) or stops answering (`hang`).
3. **Ledger.** The drill flushes the gateway's ledger, sums it per provider for the
   drill's two keys, and compares requests, input tokens and output tokens with each
   fake's own count of what it served.

Gateway overhead is read from the gateway's Prometheus histogram
`switchyard_gateway_overhead_seconds`: each request's total time minus the time spent
waiting on providers and in retry backoff, differenced between scrapes before and after
the run.

The machine: one VM with 2 vCPUs (Intel Xeon, 2.1 GHz) and 8 GB of memory, running the
gateway, both fakes and the load generator, plus PostgreSQL, the OpenTelemetry
Collector, Jaeger, Prometheus and Grafana for the Compose runs. Tracing was on for the
Compose runs and off for the plain-process run.

Routing config for the runs: one retry per provider, timeouts of 1 s to connect, 2 s to
the first streamed token and 10 s in total, circuit breakers opening after 5 consecutive
failures with a 10 s cooldown.

## Rate limits

Every run: 60 requests answered, 90 refused with `429 rate_limit_exceeded` and a
`Retry-After` header, nothing else. A refused request is never written to the ledger.

## Outage with errors, 50 requests/s for 40 s, Compose

fake-a answered 503 from second 10 to second 26.

| Window | Requests | Served by | Latency p50 / p95 / max |
|---|---:|---|---|
| before | 500 | fake-a 480 (20 cache hits) | 11.2 / 29.1 / 49.3 ms |
| during | 800 | fake-b 768 (32 cache hits) | 8.2 / 19.2 / 212.7 ms |
| after | 700 | fake-a 474, fake-b 199 (27 cache hits) | 7.7 / 14.6 / 50.2 ms |

No client errors in 2,000 requests. fake-a's circuit opened within the first few
failures; the 199 requests that went to fake-b after recovery are the cooldown running
out before the next trial request found fake-a healthy. Gateway overhead: p50 0.55 ms,
p95 2.05 ms.

| Provider | Ledger: requests / in / out | Provider's count |
|---|---|---|
| fake-a | 1,014 / 9,456 / 16,224 | 1,014 / 9,456 / 16,224 |
| fake-b | 967 / 9,079 / 15,472 | 967 / 9,079 / 15,472 |

That is 1,981 billed requests: 1,921 from the outage phase (2,000 minus 79 cache hits,
which no provider served) plus the 60 answered in the rate-limit burst. Both sides
counted the same requests and the same tokens.

## Outage with a hanging provider, 30 requests/s for 30 s, Compose

fake-a stopped answering from second 7.5 to second 19.5.

| Window | Requests | Served by | Latency p50 / p95 / max |
|---|---:|---|---|
| before | 225 | fake-a 218 | 13.0 / 21.5 / 35.5 ms |
| during | 360 | fake-b 343 | 10.6 / 10,019.8 / 10,052.7 ms |
| after | 315 | fake-a 288, fake-b 11 | 9.4 / 22.8 / 72.9 ms |

No client errors in 900 requests, and the ledger matched exactly (fake-a 566 requests,
fake-b 354). The slow tail during the outage is the requests that reached fake-a before
its circuit opened: streams gave up after the 3 s first-token budget and fell back, and
non-streaming requests waited for the 10 s total timeout. Once 5 timeouts had
accumulated, the circuit opened and requests went straight to fake-b. Traffic returned
to fake-a within half a second of its recovery.

## Outage with errors, 100 requests/s for 40 s, plain processes

The same drill with the gateway and fakes as plain processes (no Docker, no tracing),
at twice the rate.

| Window | Requests | Served by | Latency p50 / p95 / max |
|---|---:|---|---|
| before | 1,000 | fake-a 956 | 5.1 / 9.2 / 43.7 ms |
| during | 1,600 | fake-b 1,516 | 5.1 / 8.8 / 189.3 ms |
| after | 1,400 | fake-a 955, fake-b 389 | 5.1 / 8.8 / 53.2 ms |

No client errors in 4,000 requests; ledger exact (fake-a 1,971 requests, fake-b 1,905).
Gateway overhead: p50 0.52 ms, p95 0.98 ms.

## At saturation: 100 requests/s on Compose

With the whole observability stack sharing the same two vCPUs, 100 requests/s ran the
machine at 85–90% CPU. Latency climbed to a p50 of 1.0–1.4 s and the load generator
managed 89 requests/s. The checks still passed: no client errors, the ledger matched,
and gateway overhead stayed at a p95 of 42 ms. Before the outage even started, 161
requests fell back to fake-b because the starved fake-a missed its first-token budget,
which is the fallback doing its job. A Locust run at 100 users for 60 s on the same
stack completed 5,947 requests with no failures, with client-side latency similarly
dominated by CPU contention (p50 440 ms). These numbers describe the sandbox, not the
gateway's capacity, which Phase 6 measures on GKE.

## What the drills caught

**A recovered provider stayed skipped.** The first hang drill failed its "traffic
returns to fake-a" check: nothing went back to fake-a in the 10 s after it recovered.
Requests already waiting on fake-a when its circuit opened kept timing out over the
following 10 s, and each timeout restarted the cooldown. The breaker now ignores results
from calls that started before the circuit opened
([ADR 5](adr/0005-timeouts-retries-and-breakers.md)), and the same drill then saw
traffic return within half a second.

**Keep-alive race.** One 100 requests/s run had a single client error: "server
disconnected without sending a response". The server's idle keep-alive timeout (5 s) was
the same as the client's, so the client could reuse a connection the server was in the
middle of closing. The gateway now keeps idle connections for 75 s
(`SWITCHYARD_KEEPALIVE_SECONDS`), longer than clients and load balancers keep theirs.

**Per-chunk trace spans.** With tracing on, the FastAPI instrumentation made a span for
every chunk of every streamed response. Those spans are now off; each request still gets
its request span, one span per upstream attempt, and the upstream HTTP call.

## Reproduce

```bash
make up
make drill          # 50 requests/s, provider returns 503s
make drill-hang     # 50 requests/s, provider hangs
uv run python scripts/drill.py --rps 100 --duration 40 --report report.json
```
