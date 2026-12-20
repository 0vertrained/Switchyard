# 11. Routing policies run in shadow, then as guarded canaries

Status: accepted, December 2026

## Context

Phase 5's router picks the model each request needs, to send easy requests to cheap models and hard
ones to strong models. A router that picks wrong costs money, or quality, on real traffic. Its picks
can be judged in two ways:
- **At once:** whether the request failed, how long it took, and what it cost.
- **After the fact:** whether the answer was good, by grading samples with the eval engine, which
  takes judges and sometimes a person.

The routes Phase 1 built are static lists of targets with fallbacks. Every request already records
the routing config's version (ADR 0001).

## Decision

- **A policy is configuration.** The first policies are rules on what is known before a request is
  sent: its task tag, its estimated prompt size, whether it streams, and whether it brings tools. A
  learned policy later takes the same place.
- **Shadow first.** A route can name a shadow policy, asked on every request and never followed. The
  request log records its pick beside the target the route planned, and what the pick would have cost
  for the same tokens.
- **Then a canary.** A route can send a share of its traffic by a policy:
  - The policy's pick goes first, and the route's own targets stay behind it, so a bad pick falls back
    rather than fails.
  - The arm is drawn per session, so an agent's run is routed one way throughout.
  - A guard switches the canary off once its failures, median latency or cost a request are worse than
    the rest of the route's by more than set margins. It writes what it saw to the audit log.
  - An admin can pause or resume a canary. A pause never waits on the audit log; a resume is recorded
    first.
- **Quality is not in the guard.** It is not known at the time of the request. A policy goes from
  shadow to a canary only after the eval engine's comparisons, which grade each candidate's answers to
  the same sampled prompts, show that its picks answer as well. Grading samples of each canary arm on
  a schedule is the next step.
- **The guard's state is in memory on each replica,** as the rate limits are (ADR 0003). Each replica
  judges its own traffic, and a restart judges afresh.
- **The new facts go to the request log and the warehouse** (`shadow_picks`, `canary_arms`), not the
  Postgres ledger, which stays the record of what was spent.

## Consequences

- A policy can be watched on all of a route's traffic for nothing, and tried on a few percent of it,
  with the route's own targets as the net.
- With several replicas, each judges a smaller sample, so each takes longer to reach its minimum. The
  combined picture is in the warehouse, not in any one replica.
- A canary drawn per session gives few, large units for a workload of few sessions, such as
  Ensemble's runs. The guard's minimums count requests, not sessions, so a single bad run can switch a
  canary off.
