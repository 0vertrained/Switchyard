# What Switchyard found: cost and quality results

Switchyard is an LLM gateway built to answer one question: can a gateway that sees every request,
its task and its cost, send each one to the cheapest model that answers it well, and prove it? It
was built in eight phases over December 2026 and ran in front of a real workload,
[Ensemble](https://github.com/0vertrained/Ensemble), an agent team that designs, writes, reviews and
tests code. This page puts the phases' results together. Each section links the page with the detail.

## The short version

- **The gateway is cheap to run and does what it says.**
  - In the failure drills on Compose, up to 100 requests a second, it failed over with no client
    errors. Its ledger matched the providers' own counts to the request and the token in every drill.
  - Pushed past its capacity on GKE with a provider hanging, requests waited too long and ran out of
    time on both targets: 915 of 5,363 failed.
  - On GKE, a replica of half a vCPU carried about 100 requests a second, adding about a millisecond
    at p95 at half that load, and capacity grew with replicas.
- **On Ensemble's real prompts, the cheap model it was using was the wrong one.** Ollama Cloud's
  Gemma 4 31B passed 43–45% of graded answers; Claude Haiku 5.5 passed 91–94% for twice the price,
  a third of a cent a call. Ensemble's route now tries Haiku first.
- **A learned router did not beat the best single model on this traffic.** A router that knew which
  prompts a cheaper model gets right would pass every prompt for about a tenth more than Haiku alone.
  But the agent's role and the prompt's size, which the gateway knows before it sends a request,
  don't say which prompts those are. The learned per-role policy is Haiku everywhere. Nothing it
  would route was shipped.
- **A model on one consumer GPU did not pay its way.** An RTX 3090 served Gemma 4 31B at 35 tokens
  a second, slower than the cloud and no cheaper a token at home electricity prices.
- **Measuring found more faults than testing did.** Eight faults are listed below with their fixes,
  all but one found by running the system on real traffic or real infrastructure. Each would have
  quietly made a number wrong.

## Is the gateway reliable, and what does it cost to run?

| | Result | Where |
|---|---|---|
| Provider returning errors, 50 requests a second | 2,000 requests, 0 client errors; traffic went back to the recovered provider when its circuit's cooldown ran out, about 4 seconds later | [Phase 1](phase-1-results.md) |
| Provider hanging, 30 requests a second | 900 requests, 0 client errors; traffic back on the recovered provider within half a second | [Phase 1](phase-1-results.md) |
| Provider hanging, two replicas asked for 200 requests a second, past their capacity, on GKE | 915 of 5,363 requests failed: queued requests missed both targets' time budgets | [Phase 6](phase-6-results.md) |
| The ledger against the providers' own counts | Exact, to the request and the token, in every drill on Compose and on GKE | Phases [1](phase-1-results.md) and [6](phase-6-results.md) |
| Gateway overhead, one replica, 50 requests a second on GKE | 0.5 ms p50, 1.0 ms p95 | [Phase 6](phase-6-results.md) |
| What one half-vCPU replica carries before its own time nears 50 ms | About 100 requests a second | [Phase 6](phase-6-results.md) |
| Four replicas | 246 requests a second (all the load generator could send), 0 errors, 9 ms p95 | [Phase 6](phase-6-results.md) |
| The warehouse against the ledger | 86,654 requests on BigQuery from GKE, and the Mac's real traffic on DuckDB and BigQuery: every request and cent agreed, but one | [Phase 4](warehouse.md), [Phase 6](phase-6-results.md) |
| A day on GKE Autopilot, from Terraform to teardown | About a dollar, at list prices | [Phase 6](phase-6-results.md) |

Two objectives, 99.5% of requests answered and 99% of answers with at most 50 ms of the gateway's own
time, run as Prometheus rules with multi-window burn-rate alerts that need enough requests to page.
That rule matters for a gateway that can go hours between calls ([slos.md](slos.md)).

## What does quality cost on real traffic?

142 of Ensemble's own calls were sampled through the gateway, and the answers Ensemble got, from
Claude Haiku 5.5, were kept. Five models then answered the same prompts. Claude Sonnet 5.5 and Claude
Opus 5.5 graded every answer, and a person graded the answers they disagreed on. On the 82 prompts
every model answered:

| Model | Pass | Cost a prompt |
|---|---|---|
| Claude Haiku 5.5 | 94% | $0.0037 |
| GLM 5.4 | 71% | $0.055 |
| Kimi K2.7 Code | 70% | $0.022 |
| DeepSeek V4.1 Flash | 65% | $0.0061 |
| Gemma 4 31B (Ensemble's default until then) | 43% | $0.0018 |
| The best router possible, prompt by prompt | 100% | $0.0041 |
| The learned policy, on prompts it had not seen | 94% | $0.0037 |

What came of it:
- **Ensemble's route went from Gemma first to Haiku first.** DeepSeek V4.1 Flash now answers when
  Anthropic cannot.
- **A routing policy is watched before it is trusted.** It runs in shadow first: asked on every
  request, its pick recorded beside what was done, never followed. Then it runs as a canary, a share
  of the traffic, with a guard that switches it off when its errors, latency or cost get worse.
- **Policies are scored offline on graded answers before either.** The first hand-written policy
  scored no better than the route's own model at twice the cost, and was retired from shadow
  ([router.md](router.md)).

## Can the numbers be trusted?

The two judges agreed within a point on 92% of answers (Cohen's kappa 0.47 on pass or fail), and the
person sided with each of them about equally on the 22 disputes ([Phase 3](phase-3-results.md)).
Grading every dispute by hand is the slow part, so the person's 22 grades were used to choose a rule
for the rest:

| Rule for a dispute nobody graded | Matched the person's pass or fail |
|---|---|
| The higher judge's score | 19 of 22 |
| The two judges' mean | 2 of 22 |

The mean would have failed nearly every disputed answer the person passed. The higher judge's score
is the rule now, every report says how many disputes it settled, and a hand grade replaces it.

The comparisons have limits, stated with them:
- **The candidates answered without Ensemble's tool definitions,** which the samples do not keep.
  DeepSeek V4.1 Flash asked to call a tool on 54 of 142 prompts.
- **The prompts carry Haiku's own earlier answers,** since an agent's later calls follow its earlier
  ones.
- **Anthropic models judged an Anthropic model.**
- **142 calls is one weekend of one workload.**

## Faults found by measuring

| What went wrong | How it was found | The fix |
|---|---|---|
| A recovered provider stayed skipped: timeouts from calls started before the circuit opened kept restarting its cooldown | Phase 1's hang drill | The breaker ignores results from calls that started before it opened (ADR 0005) |
| A client could reuse a connection the server was closing | One error in a 100-a-second drill | The server keeps idle connections longer than clients do |
| Every answer in model comparisons was held to 4,096 tokens, a judgment's length | GLM 5.4 and Kimi K2.7 Code scoring far below Haiku | Answers may run to 32,000 tokens ([Phase 3](phase-3-results.md)) |
| An empty answer was dropped, not graded, taking a model's worst prompts out of the comparison | Reading the first comparison's counts | Judged as the nothing it is |
| A reply asking to call a tool was graded as an empty answer | Sending one of Kimi's "empty" prompts again | Counted apart, as the samples leave such replies out |
| The canary guard judged latency by ratio alone, so noise on fast requests could stop a canary | A test that failed at random | It also needs a real margin, half a second |
| Kubernetes restarted a busy gateway, turning load into refused connections | The GKE capacity sweep | Readiness takes a busy replica out; liveness waits a minute ([Phase 6](phase-6-results.md)) |
| A request answered just before a restart was in the ledger but not the request logs | The warehouse's reconcile against the ledger, on BigQuery | Docker now waits 45 seconds for the gateway's graceful shutdown |

## What it cost to find out

The model calls behind all of this came to $75.63 at list prices over four days, by the gateway's own
ledger:
- $56.37 for the judges, 1,922 judgments
- $18.26 for the candidate models answering Ensemble's prompts
- $1.00 for Ensemble's own work, 296 calls

The day on GKE was about a dollar, and BigQuery stayed in its free tier.

## What would come next

- **A policy that learns from the prompt itself.** Role and size could not say which prompts a cheap
  model gets right, and the prize was 6 points of passing for a tenth more spend. A policy reading the
  prompt would need hundreds more graded samples to fit and check without fooling itself.
- **Grading samples of each canary arm on a schedule,** so quality joins errors, latency and cost
  among the guard's numbers.
- **A load generator with more than one process,** to find what four replicas carry; the drill's 246
  requests a second was its own limit, not theirs.
