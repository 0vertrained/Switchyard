# The eval engine (Phase 3)

The gateway knows what each model costs. The eval engine measures what each one is worth: it sends a
suite of inputs to several models, grades the answers, and writes the results as Parquet, so the
router (Phase 5) can learn which model each kind of request needs.

## What a run does

```mermaid
flowchart LR
    cli["switchyard-evals run"] -->|starts| wf["EvalRun workflow<br/>(Temporal)"]
    wf -->|"item by item, every model,<br/>a few at a time, under the cap"| act["answer_item"]
    act -->|"X-Switchyard-Task: eval.&lt;suite&gt;<br/>X-Switchyard-Session: eval:&lt;run&gt;"| gw["Switchyard gateway"]
    gw --> providers["Anthropic, Ollama, ..."]
    act -->|"each answer, once paid for"| folder[("data/evals/&lt;run&gt;/")]
    wf -->|"judge_item, if graded by a judge"| gw
    wf -->|finish| out[["results.parquet<br/>summary.json"]]
```

- **Every call goes through the gateway**, with the eval engine's own key. So the ledger shows each run's
  spend under its session, the key's daily budget stops a runaway run even if the engine's own cap did
  not, and the models behave as they will in production.
- **A spending cap.** A new call starts only while the run has spent less than its cap. A run can go over
  by what is already in flight, never more. Items go out one at a time to every model, so a run the cap
  stops early has about as much of the suite from each model.
- **Crash-safe without paying twice.** A worker that dies is replaced: Temporal replays the run on the
  next worker and does not repeat a call it recorded. Every answer is also written to the run's folder the
  moment it is paid for, and read back instead of asked again, which covers a call paid for just before
  the crash. Calls beat every few seconds, so a dead worker's calls move within 30 seconds.
- **Failures are results, not crashes.** A call is tried four times with backoff; one that still fails,
  or fails for good (a model the key may not call, a spent budget), is recorded as failed and scores 0.

## Suites

A suite is a `.jsonl` or `.parquet` file, one item per line or row:

| Field | Meaning |
|---|---|
| `id` | a name for the item, unique in the suite |
| `prompt` or `messages` | one user message, or the chat messages to send |
| `reference` | the right answer or label; empty when only a judge can grade |
| `task` | optional: what the item is for, sent as its task tag |
| `answer` | optional: an answer already given, graded under the model name `recorded` without asking again |

`evals/suites/smoke.jsonl` is twenty short questions with one right answer each: arithmetic, dates,
letters, facts and a label. It is what CI runs.

## Graders

| Grader | Scores |
|---|---|
| `exact` | 1 when the answer is the reference, ignoring case, punctuation and articles |
| `last_line` | `exact` on the answer's last non-empty line, for models that show their working first |
| `token_f1` | the overlap of the answer's words with the reference's, from 0 to 1 |
| `label` | 1 when the answer's first word or line is the reference label |
| `judge` | a model scores the answer from 1 to 5 against the request and the reference, if any; 4 or more passes |
| `none` | nothing: the run only answers, for a comparison to judge later (below) |

The summary gives each model's mean score with a 95% bootstrap interval, its pass rate, what it cost,
and its median and 95th-percentile latency. Two models whose intervals overlap may not really differ.

## Run it on the Mac

With Switchyard set up by `deploy/mac/setup.sh`:

```bash
bash ~/Switchyard/deploy/mac/evals.sh                 # the smoke suite, four Claude models, $1 cap
bash ~/Switchyard/deploy/mac/evals.sh smoke --cap 0.50
bash ~/Switchyard/deploy/mac/evals.sh smoke --judge anthropic/claude-sonnet-5-5   # judge-graded
```

The first time, it starts Temporal and the eval worker beside the gateway and makes the engine a key of
its own: only the models it compares, at most $5 a day, no samples. Results are in
`~/Switchyard/data/evals/<run>/`, and runs can be watched in Temporal's UI at http://localhost:8233.

## Grading Ensemble's real answers, and checking the judge

A judge is only worth its scores if they match a person's. Switchyard keeps about one in five of
Ensemble's calls (redacted, on the Mac only), so the engine can grade real work, not only the smoke suite:

```bash
bash ~/Switchyard/deploy/mac/evals.sh samples                       # Ensemble's kept calls, as a suite
bash ~/Switchyard/deploy/mac/evals.sh grade ensemble-YYYYMMDD       # grade them by hand
bash ~/Switchyard/deploy/mac/evals.sh judge ensemble-YYYYMMDD       # Sonnet 5.5 grades the same answers
bash ~/Switchyard/deploy/mac/evals.sh agreement ensemble-YYYYMMDD   # how far the two match
```

- `samples` writes `data/evals/suites/ensemble-<date>.jsonl`: each kept call's messages, its task tag (the
  agent role) and the answer Ensemble got. Calls cut short when kept, and answers that were only tool
  calls, are left out.
- `grade` opens a page at http://localhost:8899: one answer at a time. The message the answer replies to
  is open above it; the system prompt and earlier turns are folded, to open only when the answer's form or
  the role's rules matter. Press 1 to 5 (the judge's own scale), S to skip an answer you cannot judge
  without facts you lack, and N to add a note. Each grade is saved to `data/evals/grades/<suite>.jsonl` as
  you give it, so you can stop and come back; the latest grade for an item counts, and skips are left out
  of the judge check.
- Items come one from each agent role in turn (`--order balanced`), so stopping at the target (`--target`,
  100) still covers every role about evenly. `--order task` shows one role at a time instead, which is
  quicker to grade but leaves later roles short if you stop early. The page counts toward the target and,
  after a few grades, says about how long is left.
- The page never shows the judge's scores, and nothing is filled in for you. The hand grades are the
  check on the judge; a grade nudged by a suggestion would measure the suggestion instead.

How to grade, which the page shows too:

1. Read the last message, then the answer. Open the system prompt only when the answer's form or the
   role's rules matter, such as a reply that must be JSON.
2. Decide pass or fail first: would you let this answer through as it is? Yes is 4 or 5; no is 1 to 3.
3. Then pick within: 5 nothing you would change; 4 small lapses that would not mislead anyone or break
   anything; 3 the core is right but something real needs fixing; 2 mostly wrong, or the wrong form;
   1 wrong, empty, or a refusal without reason.
4. Grade the answer, not its length or effort. A short right answer is a 5.
5. Skip (S) rather than guess when you cannot tell whether it is right.
6. Note only where you hesitated, such as why a 3 and not a 4.
7. Do not look at the judge's scores until you are done.
- `judge` runs the suite with the model name `recorded`: nothing is asked again, the judge only grades the
  answers the suite holds. Each judgment sends the whole request, so long agent prompts cost more; the
  cap ($3 by default, `--cap` to change) stops it, and the summary says how many were not judged.
- `agreement` compares the newest judge run of the suite with your grades, over the items both graded:
  how often the scores are equal and within one, how often both pass or both fail, Cohen's kappa on
  pass or fail (agreement beyond chance), whether the judge grades higher or lower on average, and the
  items where the two are furthest apart, which are the ones worth reading.

About a hundred hand grades make the numbers worth quoting. The same commands work on any suite with an
`answer` column.

### Two judges, and you only where they disagree

A hundred hand grades take an evening. Two strong judges from different model sizes cut that to the
answers they disagree on:

```bash
bash ~/Switchyard/deploy/mac/evals.sh panel ensemble-YYYYMMDD               # Sonnet 5.5 and Opus 5.5 both grade it
bash ~/Switchyard/deploy/mac/evals.sh grade ensemble-YYYYMMDD --disputed    # grade only where they disagree
bash ~/Switchyard/deploy/mac/evals.sh panel ensemble-YYYYMMDD --report      # the result, with your grades
```

- An answer is disputed when the two scores are two or more points apart, or one judge passes it and the
  other fails it. `grade --disputed` shows only those, furthest apart first, and counts only their grades.
- `panel` says how often the judges agree (the same numbers as `agreement`, judge against judge), then
  settles every answer: by the judges' mean where they agree, by your grade where they do not, or leaves it
  waiting for you. It scores the suite on the settled answers and says, over the disputes you graded,
  which judge you sided with.
- `--judges A,B` picks the two (each within `--cap`, $3 by default); `--runs` on the Python command picks
  two finished runs. Choose judges unlike the model whose answers they grade where you can: a judge tends
  to like its own family's answers, so Claude judges grading Claude's fallback answers run a little kind.

### Judging in batches, at half the price

Judging is most of what an eval costs, and nobody waits on a judge. `--batch` sends a run's judgments
through Anthropic's batch API, by way of the gateway (ADR 0008), at half the price:

```bash
bash ~/Switchyard/deploy/mac/evals.sh panel ensemble-YYYYMMDD --batch --cap 12    # both judges, side by side
bash ~/Switchyard/deploy/mac/evals.sh judge ensemble-YYYYMMDD --batch --cap 6     # one judge
```

- All of a run's judgments go at once, in as few batches as the gateway takes, and the run checks on them
  every minute until they end. Most end within the hour; any not done in a day expire, unbilled, and show
  as unjudged, so running the same run again judges just those.
- A batch is sent only if its worst case fits under the run's cap and the eval key's daily budget: every
  prompt at one token per two and a half characters and every judgment as long as it may be (4,096
  tokens). That is about twice the likely cost, so set `--cap` and the key's budget with it in mind; the
  run says how much it needed when the cap is too low. For the 142 answers in `ensemble-20261220` the worst
  case is $5.33 for Sonnet 5.5 and $10.65 for Opus 5.5, against about $2.60 and $5.13 likely. The eval
  key's default budget, $5 a day, is too small for either worst case, and so is the panel's default cap.
- Once a batch's judgments are saved in the run's folder, the run deletes the batch, so Anthropic stops
  holding the prompts and answers (it would keep them 29 days otherwise).
- Only judges whose provider has a batch API can batch, which today means the Anthropic models.

### Comparing models on Ensemble's prompts

A suite of Ensemble's samples can also be answered again by other models, to see which would have done
the work as well for less. A model asked twice gives two different answers, and two judges must grade the
very same answer for their agreement to mean anything, so a comparison goes in three steps:

1. Each model answers the suite's prompts once, in one run that grades nothing (`--grader none`).
2. Each model's answers become a suite of their own, a replay, named for the model
   (`ensemble-20261220-kimi-k2.7-code`): the same prompts, with that model's answers as the recorded
   ones. An item it failed to answer is left out of its replay, not graded as an empty answer.
3. Both judges grade each replay, as they grade any suite, and the panel settles each answer: by the
   judges where they agree, by you where they don't.

```bash
bash ~/Switchyard/deploy/mac/evals.sh budget 60
bash ~/Switchyard/deploy/mac/evals.sh compare ensemble-20261220 --batch \
  --models ollama-cloud/gemma4:31b,ollama-cloud/kimi-k2.7-code,ollama-cloud/glm-5.4
bash ~/Switchyard/deploy/mac/evals.sh grade ensemble-20261220-kimi-k2.7-code --disputed   # for each model
bash ~/Switchyard/deploy/mac/evals.sh compare ensemble-20261220-20261221-090000-ab12 --report
bash ~/Switchyard/deploy/mac/evals.sh budget 5
```

The report puts each model beside the suite's recorded answers, the ones Ensemble got in production:
answered, settled and still to grade; the score and pass rate over its own settled answers; the same over
only the prompts every model has a settled answer for, which is the fairer comparison; what its answers
cost; what judging them cost; and its median latency.

- Each answer may run to 32,000 tokens, as Ensemble's own requests may through the gateway, and
  each call to 35 minutes. Until December 20, 2026 answers were held to 4,096 tokens, a judgment's
  length: models that think first ran out before answering, so comparisons made before then grade
  them on cut-off answers.
- A reply that only asks to call tools (an agent's next step, such as reading a file first) is
  not an answer a single reply can show: it is counted apart, as failed with that reason, as the
  samples leave out production replies that were only tool calls. An answer that came back empty
  is judged as the nothing it is.
- Answers are asked two at a time across all the models (`--concurrency`), since Ollama Cloud's plans
  allow three requests at once and Ensemble may be using one. Ensemble's prompts are long (about 13,000
  tokens in and 4,400 out on average), so three models on 142 prompts take a few hours.
- `--answer-cap` (default $20) stops the answers, all models together, at that price; `--cap` (default
  $12) is each judge run's, one per judge per model. Every model on the comparison needs a price in the
  config: the gateway refuses to call a model it cannot price.
- Judged in batches, each model's two judge runs hold back about $16 of the eval key's budget while they
  run (twice the likely $7.70, as above). All the models' batches go at once, so raise the key's budget
  with `evals.sh budget` for the day (three models: about $50 held for judging, plus the answers) and
  put it back to $5 after. The key, let call more models, keeps its budget and what it spent that day.
- The runs go on in Temporal if the command stops (a closed terminal, a sleeping Mac). The command prints
  the comparison's run id first; the same command with `--run-id RUN` picks up where it stopped, paying
  again for nothing. `compare RUN --report` reports at any point, from what is in the runs' folders.
- Disputes you have not graded can be settled by a rule instead of waiting: `--disputes higher`
  (the higher judge's score) or `--disputes mean`, on `compare RUN --report` and `policies RUN`.
  The report says how many each rule settled, and a hand grade always replaces it. Prefer higher:
  on the 22 disputes first graded by hand, it had the person's pass or fail 19 times, the mean twice
  (the person passed 19; the mean would have passed 1).
- `evals.sh policies RUN` scores the gateway's routing policies on a comparison's graded answers,
  beside each model alone and the best possible router (docs/router.md).
- The warehouse keeps replays apart from the requests they were sampled from: `request_grades` and
  `graded_requests` grade the answers Ensemble got, not another model's (see docs/warehouse.md).

## Regression gates

A change to a route, a prompt or a model should not quietly make answers worse. Keep a good run as the
suite's baseline, then gate later runs of the same suite against it:

```bash
switchyard-evals baseline smoke-20261219-101500-ab12       # keep this run as smoke's baseline
switchyard-evals gate smoke-20261220-093000-cd34           # exit 0 pass, 1 fail, 3 cannot tell
switchyard-evals gate RUN --baseline OTHER_RUN --max-drop 0.03 --max-cost-rise 0.2
```

On the Mac: `bash ~/Switchyard/deploy/mac/evals.sh baseline RUN` and `evals.sh gate RUN`, with the same
options.

The gate sets the run beside the baseline model by model, over the items both runs tried (items the cap
left out are not compared), and fails when:

| Check | Fails when |
|---|---|
| score | the mean score fell by more than `--max-drop` (0.05), and the whole 95% interval of the change is below zero |
| failures | the share of failed calls rose by more than `--max-failure-rise` (0.05) |
| cost | the cost of the items both answered rose by more than `--max-cost-rise`, if one is set |
| missing | a model in the baseline is not in the run (`--models` picks which to check) |

Because each item is compared with itself, the noise of which items are hard cancels out, and the interval
comes from a paired bootstrap. A fall past the tolerance that chance could explain passes; a model whose
whole interval is above zero is marked better. With fewer than `--min-items` (10) items in common the gate
says it cannot tell. A run of another suite, or graded another way, is refused: its scores are a different
measure. The verdict and every number behind it are written to the run's folder as `gate.json`.

A baseline is kept per suite and grader in `data/evals/baselines/`, as a copy of the run's results with a
note of which run it was, so the run's own folder can be cleared away.

## Run it anywhere else

```bash
docker compose --profile evals up -d --build           # Temporal and a worker, beside the stack
docker compose exec evals switchyard-evals run /app/suites/smoke.jsonl \
  --models anthropic/claude-haiku-5-5,anthropic/claude-sonnet-5-5 --cap 1
docker compose exec evals switchyard-evals report <run id>
docker compose run --rm -p 127.0.0.1:8899:8899 evals switchyard-evals grade SUITE --host 0.0.0.0
docker compose exec evals switchyard-evals agreement SUITE
docker compose exec evals switchyard-evals baseline <run id>
docker compose exec evals switchyard-evals gate <run id>
```

The worker needs `SWITCHYARD_EVALS_KEY`, a gateway key allowed to call the models under test. Without
Docker: `switchyard-evals worker` and `switchyard-evals run`, with `TEMPORAL_ADDRESS`,
`SWITCHYARD_EVALS_URL` and `SWITCHYARD_EVALS_KEY` set. `make eval-smoke` runs the CI check against the
Compose stack.

## Tested

`evals/tests` runs whole runs on a real Temporal dev server, with fake models: four models finish; the cap
stops new calls and the cut falls evenly across models; a call that fails for good is recorded and the run
goes on; a judge grades, one call at a time or in batches; a batch whose worst case is over the cap is not
sent, and a rerun with a higher cap judges what it left; recorded answers are judged without a single call
to a model; a worker killed with calls in flight is replaced by another that finishes the run with
every answer paid for once; and a comparison asks each model once, has both judges grade each model's own
answers in batches, waits on your grades for the disputed ones, settles them when run again without a
single new call, leaves out a model that answered nothing, and does not overwrite another comparison's
replays. The gateway's batches are tested against a fake of Anthropic's batch API:
counted once however often they are read, refused when their worst case would overspend, never sent twice
under one idempotency key, counted by the sweep when nobody reads them, and readable only by their key. The
agreement numbers are checked against hand-worked cases, and the grading page's API against a live server.
The gate is checked on runs with a real drop, a drop within the tolerance, a drop chance could explain,
more failed calls, dearer answers, items the cap left out, a missing model and a different suite, and its
commands on their exit codes. CI also runs the smoke suite through the real gateway.

## Results

How far the judges agreed with each other and with a person on Ensemble's answers, and how models
compared on the same prompts, are in [phase-3-results.md](phase-3-results.md).
