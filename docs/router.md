# Routing policies, in shadow and as canaries (Phase 5)

Phase 5 is a router that learns which model each request needs. Before any policy is trusted with
real traffic, the gateway can watch it two ways. A learned policy will be watched the same way.
This page covers both, and the first policies: rules written by hand.

## Policies

A policy picks the model a request should try first. It works only from what is known before
anything is sent:
- its task tag (`X-Switchyard-Task`, such as `ensemble.reviewer.review`)
- the size of its prompt, estimated from its characters
- whether it streams
- whether it brings tools

Its rules are tried in order, and the first that matches picks. Where none matches, a policy's
`default` picks, or with no default, the route's own first target.

```yaml
policies:
  hard-roles:
    rules:
      - when: {task: ["ensemble.security.*", "ensemble.tech_lead.defect_report"]}
        target: {provider: ollama-cloud, model: kimi-k2.7-code}
      - when: {max_input_tokens: 4000, tools: false}
        target: {provider: anthropic, model: claude-haiku-5-5}
```

Every condition given in `when` must hold: `task` (one pattern or several), `min_input_tokens`,
`max_input_tokens`, `stream` and `tools`. Every model a policy can pick needs a provider and a price
in the config, as route targets do. The config is refused otherwise.

## Shadow: asked, recorded, never followed

```yaml
routes:
  ensemble:
    targets: [...]
    shadow: hard-roles
```

On every request to the route, the gateway asks the policy what it would pick, and changes nothing.
The request log records four things beside what happened:
- the target the route planned to try first (`planned`)
- the policy (`shadow_policy`)
- its pick (`shadow_target`)
- what the pick would have cost for the same tokens (`shadow_cost_usd`)

That cost is an estimate, since another model's answer would not be the same length.
`switchyard_shadow_picks_total{route, policy, agrees}` counts the requests on which the policy agreed
with the plan, and those on which it did not.

The warehouse's `shadow_picks` table puts these side by side for each day: the plan, the pick, the
number of requests, and the cost of each. Whether the picks would have answered better comes from the
eval engine's comparisons: `evals.sh compare` grades each candidate model's answers to the same sampled
prompts (docs/evals.md).

## Canary: a share of the traffic, with the route behind it

```yaml
routes:
  ensemble:
    targets: [...]
    canary:
      policy: hard-roles
      share: 0.05
      guard: {min_requests: 20, window: 200, max_error_rate_rise: 0.05, max_latency_ratio: 1.5, max_cost_ratio: 1.25}
```

- **The canary's share** of the route's requests tries the policy's pick first. The route's own
  targets come behind it as the fallback, so a pick that fails is answered the usual way.
- **The arm is drawn per session** where the caller names one (`X-Switchyard-Session`), so all of an
  Ensemble run stays on one arm. A request with no session is drawn on its own.
- **Recorded:** each request's `arm` (`canary` or `static`) and the `policy` that routed it go in the
  request log and in an `X-Switchyard-Arm` response header.
- **The guard** keeps each arm's latest requests (`window`). Once both have at least `min_requests`, it
  switches the canary off when the canary's are worse than the rest of the route's in any of three ways:
  - more failed requests on the gateway's side (status 500 and up), by more than `max_error_rate_rise`
  - a median latency more than `max_latency_ratio` times the rest's
  - a mean cost a request more than `max_cost_ratio` times the rest's

  The defaults are the values above. Cache hits are left out.
- **When the guard switches a canary off,** it logs a warning, writes `canary.switch_off` to the audit
  log with what it saw, and sets `switchyard_canary_active{route}` to 0. All the route's traffic then
  goes by its own targets.
- **The admin API:**
  - `GET /admin/canaries` shows each canary's state and both arms' numbers.
  - `POST /admin/canaries/<route>/pause` switches a canary off. It takes effect even if the audit
    log cannot be written.
  - `POST /admin/canaries/<route>/resume` runs it again, judged afresh. It is written to the audit
    log first.
- **The warehouse's `canary_arms` table** gives each day's failures, fallbacks, latency and cost per
  arm.

Requests sent through the batch API (`/v1/batches`) go by their route's own targets: policies route
requests answered one at a time.

The guard's state is kept in memory on each replica, as the rate limits are (ADR 0003). Each replica
judges the traffic it serves, and a restart starts the canary afresh. The guard watches errors,
latency and cost because those are known at once. Quality is not: it is judged after the fact, by
grading samples of each arm's answers with the eval engine. That is why a policy goes to shadow
first, and to a canary only once the comparisons say its picks answer as well.

## Ensemble's route today

`config/ensemble.yaml` runs `hard-roles` in shadow on the `ensemble` route. It is a first policy, to
try the machinery on: security reviews and defect reports, the longest prompts with the costliest
mistakes, would go to Kimi K2.7 Code, and the rest would stay on Gemma 4 31B. Nothing is in a canary
yet.

To see what the shadow policy would have done:

```bash
bash ~/Switchyard/deploy/mac/warehouse.sh run
```

```bash
bash ~/Switchyard/deploy/mac/warehouse.sh sql "select * from switchyard_marts.shadow_picks order by day desc"
```

## Still to come in this phase

- Scoring a policy offline: for the sampled requests a comparison has graded, what its picks would have
  scored and cost beside the route's own.
- A learned policy, trained on those graded comparisons, run in shadow and then as a canary.
- Grading samples of each canary arm's answers on a schedule, so quality joins errors, latency and cost
  among the guard's numbers.
