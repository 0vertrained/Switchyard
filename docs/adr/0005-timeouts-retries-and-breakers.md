# 5. Timeouts fall back at once; breakers ignore stale results

Status: accepted, December 2026

## Context

The failure drill runs two kinds of outage: a provider that answers with errors, and
one that stops answering. They need different handling.

## Decision

- **Errors (429, 5xx, connection refused)** are retried once on the same target with
  jittered backoff, honouring `Retry-After` up to 2 seconds, then the route falls back.
- **Timeouts** fall back at once. A provider that just timed out will most likely time
  out again, and the caller has already waited once.
- **Client errors (400, 413, 422)** go back to the caller without fallback: the request
  would fail everywhere. **401, 403 and 404** fall back without retrying, since they
  mean that target is misconfigured.
- Streaming requests are only retried or moved before the first token reaches the client.
- **Circuit breakers** open after 5 consecutive failures, skip the provider for a
  cooldown, then allow one trial request. Results from calls that started before the
  circuit opened are ignored.

## Consequences

- The hang drill first failed on the last point: requests already waiting on the
  hanging provider timed out after the circuit opened and kept restarting the cooldown,
  so the provider stayed skipped for 10 seconds after it recovered. Ignoring stale
  results fixed it.
- Requests already sent to a hanging provider still wait out its timeout. Shorter
  per-provider timeouts, a per-provider concurrency cap, or streaming from providers
  internally (so a first-token timeout applies to every request) would cut that wait.
  Those are candidates once real traffic shows the need.
