# 1. Build the gateway instead of running LiteLLM

Status: accepted, December 2026

## Context

Switchyard needs a gateway in front of model providers. LiteLLM's proxy already offers
an OpenAI-compatible endpoint across many providers, with virtual keys, budgets, rate
limits, fallbacks and spend tracking. Running it would get Phase 1 done in an afternoon.

The point of Switchyard is the later phases: recording what each request needed,
evaluating models against real traffic, and replacing static routes with a learned
policy that runs in shadow mode and then as a canary. That policy has to sit on the
request path, see the request, and record its decision and version on every request.

## Decision

Build a small gateway: an OpenAI-compatible API, two adapter kinds (OpenAI-compatible
and Anthropic), routes with fallback, limits, budgets, a ledger and telemetry. Keep it
deliberately narrow. Anything a provider-specific feature needs passes through untouched.

## Consequences

- The routing decision is ours: `routing.resolve` is the seam the learned router
  replaces, and every request record already carries `policy_version`.
- The request record is designed for the warehouse and the evaluations from day one,
  rather than mapped from another tool's log format.
- We own the reliability work LiteLLM has already done: timeouts, retries, breakers,
  streaming edge cases. The failure drill and the API tests exist to keep that honest.
- Fewer providers are supported. Adding one is an adapter of a few hundred lines, and
  most providers and self-hosted servers speak the OpenAI format anyway.
