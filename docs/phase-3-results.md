# Phase 3 results

Phase 3 was to be done when the eval engine could grade models on real traffic, judges were checked
against a person, and a regression gate could fail a run that does worse. All of that holds. This page
records what the engine found on Ensemble's traffic in December 2026, what that changed, and the
mistakes in measuring that the first runs exposed. How the engine works is in [evals.md](evals.md).

## The suite

`ensemble-20261220` is 142 of Ensemble's own model calls, sampled through the gateway from December 18
to 20, 2026. They come from 10 agent roles, 87 of them from two (`developer.change_set` 47 and
`reviewer.review` 40), with 5 calls untagged. Prompts run to 12,600 tokens at the median and 32,200 at
most. Calls whose answer was only tool calls were left out, since a single reply cannot show those.

Ensemble's Ollama Cloud allowance was spent that weekend, so every sampled answer came from the route's
fallback, Claude Haiku 5.5. Those are the suite's recorded answers.

## Two judges, and a person where they disagree

Claude Sonnet 5.5 and Claude Opus 5.5 each graded all 142 recorded answers, from 1 to 5, 4 or more
passing. How far they agreed:

| | |
|---|---|
| Same score | 58% |
| Within one point | 92% |
| Same pass or fail | 85% (Cohen's kappa 0.47) |
| Sonnet against Opus | 0.25 points lower on average |

They agreed, within one point and on the same side of the pass line, on 120 answers. The other 22
were graded by hand. On those, the person was nearer Opus 10 times, Sonnet 11 times and between
them once, so neither judge stood in for the person on its own. Settled this way, the recorded answers
scored 0.830, with 88% passing.

Grading by hand is the slow part, and a later comparison left 72 disputes. A rule settles disputes
nobody has graded, and the 22 hand grades chose it:

| Rule for a dispute | Same pass or fail as the person | Answers passed (the person passed 19) |
|---|---|---|
| The higher judge's score | 19 of 22 | 22 |
| The judges' mean | 2 of 22 | 1 |

The person grades disputes more kindly than the mean does, so the mean would fail nearly every
disputed answer the person passed. The higher judge's score is the rule (`--disputes higher`). Every
report says how many disputes it settled, and a hand grade replaces it.

Judging the 142 answers one call at a time cost $15.96: Sonnet $5.37 and Opus $10.59. Batch judging,
through Anthropic's batch API and the gateway (ADR 0008), costs half.

## Models on the same prompts

Ollama Cloud's Gemma 4 31B (Ensemble's default), Kimi K2.7 Code and GLM 5.4 each answered the 142
prompts once. Both judges graded every answer, and the rule above settled the 72 disputes. On the 132
prompts every model answered:

| Model | Score | Pass | Cost a prompt | Median time |
|---|---|---|---|---|
| Claude Haiku 5.5 (recorded, in production) | 0.844 | 91% | $0.0034 | (not measured) |
| Kimi K2.7 Code | 0.674 | 69% | $0.020 | 8.8 s |
| GLM 5.4 | 0.665 | 69% | $0.052 | 37.2 s |
| Gemma 4 31B | 0.562 | 45% | $0.0017 | 2.1 s |

- Haiku's cost is what the ledger recorded for the sampled calls; the others' is what their answers
  cost at Ollama's list prices. Kimi asked to call tools on 10 prompts instead of answering, and those
  are left out. GLM thought through all 32,000 tokens without answering on 8, which count as empty
  answers.
- The best router possible with these four models, picking for each prompt the cheapest answer that
  passed, would pass 98% for $0.0058 a prompt: Haiku on 63 prompts, Gemma on 60, Kimi on 5 and GLM
  on 4. Haiku alone passes 91% for $0.0034. A router could add 7 points of passing at 1.7 times the
  cost, if it could tell beforehand which prompts Gemma would get right. A first rule-based policy,
  sending security reviews and defect reports to Kimi, passed 45%, no better than Gemma alone, and was
  retired (docs/router.md).
- The comparison's answers cost $10.73 on Ollama Cloud and their judging $21.15.

What it changed: on December 21, 2026 Ensemble's route went from Gemma first and Haiku behind to
Haiku first. DeepSeek V4.1 Flash, a coding model at $0.30 in and $1.20 out, replaced Gemma behind it,
chosen on published benchmarks and price. It has not been graded on these prompts.

## What to keep in mind

- **The candidates answered without Ensemble's tools.** The samples keep each call's messages but not
  the tools it offered, so Haiku answered in production with tools on hand and the others answered
  without them. Kimi's tool calls show the prompts expect some.
- **The prompts follow Haiku's own work.** An agent's later calls carry its earlier answers, and in
  this suite those earlier answers were Haiku's, so the others were asked to continue Haiku's work
  rather than their own.
- **Anthropic models judged an Anthropic model.** Sonnet and Opus graded Haiku's answers beside the
  others', and a judge can favour its own family. The person's grades on Haiku's disputes, and the
  size of the gap, argue against this explaining much of it, but a judge from another family has not
  been tried.
- **One suite, one weekend.** 142 calls from a handful of Ensemble runs, most of them from two roles.
  The gaps are large, but a role with few samples (2 design specs, 3 defect reports) says little on
  its own.

## What the first runs got wrong

The first comparison held every answer to 4,096 tokens, a judgment's length, not the 32,000 Ensemble's
calls allow. Models that think before answering ran out first: 96 of GLM's 142 answers and 32 of Kimi's
stopped at the limit, most with no answer at all, and passed 51% and 47% (Haiku: 88%). Looking into
those numbers found four faults, each now fixed and tested:

| Fault | What it did | Fix |
|---|---|---|
| Answers held to a judgment's 4,096 tokens | Thinking models cut off, graded on fragments | Answers may run to 32,000 tokens and 35 minutes (1cb98cd) |
| An empty answer treated as missing | A model's worst prompts dropped out of the comparison | Judged as the nothing it is (9a8c0bb) |
| A reply asking for tools read as an empty answer | Kimi's next steps graded as failures | Counted apart, as the samples leave such replies out (bf3d42a) |
| The canary guard judged latency by ratio alone | Noise on fast requests could stop a canary | It also needs a real margin, half a second (d94541e) |

That run cost $6.22 on Ollama and $14.39 in judging, and its results were thrown away. A home GPU
(an RTX 3090 serving Gemma 4 31B) was tried on the same prompts and stopped after 9 of 142, for
reasons given in [home-gpu.md](home-gpu.md).

## Reproduce

```bash
bash ~/Switchyard/deploy/mac/evals.sh panel ensemble-20261220 --report
```

```bash
bash ~/Switchyard/deploy/mac/evals.sh compare ensemble-20261220-20261220-231116-47ac --report --disputes higher
```

```bash
bash ~/Switchyard/deploy/mac/evals.sh policies ensemble-20261220-20261220-231116-47ac --disputes higher
```

The suites, answers and grades stay on the machine that ran them (data/evals). They hold the text of
real calls, so they are not in the repository.
