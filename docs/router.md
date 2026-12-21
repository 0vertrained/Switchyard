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
      guard: {min_requests: 20, window: 200, max_error_rate_rise: 0.05, max_latency_ratio: 1.5,
              min_latency_rise_s: 0.5, max_cost_ratio: 1.25}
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
  - a median latency more than `max_latency_ratio` times the rest's, and slower by at least
    `min_latency_rise_s`, so noise on fast requests switches nothing off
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

No policy runs on the `ensemble` route today. The first, `hard-roles`, ran in shadow on December 20
and 21, 2026, to try the machinery on real traffic. It would have sent security reviews and defect
reports, the longest prompts with the costliest mistakes, to Kimi K2.7 Code, and the rest to the route's
own first model. Scored offline (`evals.sh policies`) on 132 of Ensemble's prompts, its picks passed 45%,
no better than the route's first model then (Gemma 4 31B), at twice the cost, and it was retired. The
best router possible with the models compared would pass 98%, against 91% for Claude Haiku alone, the
route's first model now (docs/phase-3-results.md). A learned policy is the next candidate.

To see what a shadow policy would have done:

```bash
bash ~/Switchyard/deploy/mac/warehouse.sh run
```

```bash
bash ~/Switchyard/deploy/mac/warehouse.sh sql "select * from switchyard_marts.shadow_picks order by day desc"
```

## Scoring a policy offline

A comparison (docs/evals.md) leaves every model's answer to the same sampled prompts graded, and
what each cost. From that, the eval engine works out what a policy would have done, without sending
it any traffic:

```bash
bash ~/Switchyard/deploy/mac/evals.sh policies RUN
```

`RUN` is a comparison's run. For each prompt the policy picks a model, with the gateway's own config
and code, so a pick is the one the gateway would make. The pick's graded answer and its cost are the
result. The report puts three kinds of row side by side:
- **each model alone,** as if the route sent every prompt to it
- **each policy,** with how many prompts went to each model
- **the best any router could do with these models:** for each prompt, the cheapest answer that
  passed, or the best one where none did

The gap between the best single model and the best possible router is what a router could save. A
policy is judged by how much of that gap it closes, and at what score.

How the numbers are made:
- **Like with like:** everything is over the prompts every model has a settled answer for.
- **Recorded answers:** the answers Ensemble got in production cost nothing in the comparison, so
  their cost is what the ledger recorded for each sampled call, which `evals.sh policies` takes from
  the warehouse. Where the warehouse has no figure, the cost is estimated from the answer's length and
  the prompt's size, and marked.
- **Missing features:** the samples keep no record of whether a request streamed or brought tools,
  so a policy sees neither here.
- **Picks outside the comparison:** a policy that picks a model the comparison did not grade is
  scored on the other prompts only, and the report says how many.

## Learning a policy

```bash
bash ~/Switchyard/deploy/mac/evals.sh learn RUN[,RUN...] --disputes higher [--tolerance 0.05]
```

**How it picks:**
- **It learns from comparisons:** one or more of the same suite, so a model graded later joins those
  graded before. For each agent role (a request's task tag), it picks the cheapest model whose pass rate
  on that role is within the tolerance of the best model's there.
- **Small roles can't swing it.** A role's pass rates are pulled toward the model's rate over every role,
  as strongly as four prompts would pull them, so a role seen three times cannot talk it into a model on
  its own.
- **Roles it has not seen,** and roles whose pick is the same as the rest's, go to a default picked the
  same way over every prompt.

**How it is checked:** each prompt in turn is left out, a policy is fitted to the others, and that
policy's pick for the prompt left out is what counts. The report gives this beside the policy fitted to
every prompt, which has seen the answers it is scored on and so reads better than new traffic would.
It also gives each model alone and the best possible router.

**What comes out:** the policy is written to `data/evals/learned-policy.yaml` as rules for the gateway,
one per role whose pick is not the default, ready to run in shadow (above) and then as a canary.

## What learning found on Ensemble's traffic

Five models answered the 142 prompts of `ensemble-20261220` (docs/phase-3-results.md). DeepSeek V4.1
Flash, graded after the others, replied to 54 of them only by asking to call tools, such as reading a
file first, and those are counted apart. On the 82 prompts every model answered, both judges grading and
the higher judge settling disputes:

| | Pass | Cost a prompt |
|---|---|---|
| Claude Haiku 5.5 | 94% | $0.0037 |
| GLM 5.4 | 71% | $0.055 |
| Kimi K2.7 Code | 70% | $0.022 |
| DeepSeek V4.1 Flash | 65% | $0.0061 |
| Gemma 4 31B | 43% | $0.0018 |
| The best router possible, prompt by prompt | 100% | $0.0041 |
| The learned policy, on prompts it did not see | 94% | $0.0037 |

**The learned policy is Haiku for every role, with no rules.** At any tolerance from 0 to 10 points, no
cheaper model came near Haiku's pass rate on any agent role. The best router possible would pass every
prompt for about a tenth more, mostly by sending to Gemma the prompts Gemma gets right. But an agent's
role and its prompt's size, all the gateway knows before it sends a request, do not say which prompts
those are. Telling them apart would take signals from the prompt itself, and many more graded examples
than 82 to learn them from without fooling itself.

**So the route stays as it is:** Haiku first, and DeepSeek V4.1 Flash behind it for when Anthropic cannot
answer. A canary of a policy that picks the route's own first model every time would test nothing, so
none was run. The machinery is in place, and tested, for a policy that would do better.

## Still to come

- A policy that learns from the prompt itself, once there are enough graded samples to fit and check one.
- Grading samples of each canary arm's answers on a schedule, so quality joins errors, latency and cost
  among the guard's numbers.
