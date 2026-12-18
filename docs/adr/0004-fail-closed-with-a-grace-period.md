# 4. Fail closed on keys, with a grace period for keys already known

Status: accepted, December 2026

## Context

API keys live in PostgreSQL. If the gateway cannot reach it, it can either let
requests through unchecked (fail open), refuse everything (fail closed), or something
in between.

## Decision

All active keys are cached and reloaded every 5 seconds, so revocation takes effect
on every replica within that interval. When the database is unreachable:

- keys already in the cache keep working for a grace period (10 minutes by default);
- unknown keys get `503 key_store_unavailable`, never a pass;
- after the grace period every request gets 503.

Lookups for keys missing from the cache go to the database about 50 times per second at most
per replica, and misses are remembered for 5 seconds, so made-up keys cannot flood it.

## Consequences

- A short database outage is invisible to existing callers, and the ledger keeps their
  records in memory until it can write them.
- A key revoked during an outage keeps working on replicas that cached it, until the
  grace period ends. Shorten `SWITCHYARD_DEGRADED_GRACE_SECONDS` if that matters more
  than availability.
