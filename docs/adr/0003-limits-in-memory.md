# 3. Check rate limits and budgets in memory

Status: accepted, December 2026

## Context

Every request must pass a rate limit and a daily budget check. Doing either against a
shared store on every request adds a network round trip to the request path and makes
the database (or Redis) part of every request's availability.

## Decision

- **Rate limits:** a token bucket per key on each replica, sized to the key's
  requests-per-minute divided by the number of live replicas. Replicas announce
  themselves in a `replicas` heartbeat table every 5 seconds.
- **Budgets:** each replica keeps today's spend per key: the database total, refreshed
  every 5 seconds, plus its own spend that has not been written yet.

## Consequences

- Limits are approximate. With uneven load across replicas a key can get somewhat
  fewer requests than its limit; right after a replica joins or leaves, somewhat more.
- A key can overspend its daily budget by about its spend rate times the refresh
  interval, plus one in-flight request per replica.
- Nothing on the request path waits on a shared store, so a database outage does not
  stop traffic (see ADR 4).
- If exact limits are ever needed, a Redis-backed limiter can replace `RateLimiter`
  behind the same `check` call.
