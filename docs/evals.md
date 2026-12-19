# The eval engine (Phase 3)

The gateway knows what each model costs. The eval engine measures what each one is worth: it sends a
suite of inputs to several models, grades the answers, and writes the results as Parquet, so the
router (Phase 6) can learn which model each kind of request needs.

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

`evals/suites/smoke.jsonl` is twenty short questions with one right answer each: arithmetic, dates,
letters, facts and a label. It is what CI runs.

## Graders

| Grader | Scores |
|---|---|
| `exact` | 1 when the answer is the reference, ignoring case, punctuation and articles |
| `token_f1` | the overlap of the answer's words with the reference's, from 0 to 1 |
| `label` | 1 when the answer's first word or line is the reference label |
| `judge` | a model scores the answer from 1 to 5 against the request and the reference, if any; 4 or more passes |

The summary gives each model's mean score with a 95% bootstrap interval, its pass rate, what it cost,
and its median and 95th-percentile latency. Two models whose intervals overlap may not really differ.

## Run it on the Mac

With Switchyard set up by `deploy/mac/setup.sh`:

```bash
bash ~/Switchyard/deploy/mac/evals.sh                 # the smoke suite, four Claude models, $1 cap
bash ~/Switchyard/deploy/mac/evals.sh smoke --cap 0.50
```

The first time, it starts Temporal and the eval worker beside the gateway and makes the engine a key of
its own: only the models it compares, at most $5 a day, no samples. Results are in
`~/Switchyard/data/evals/<run>/`, and runs can be watched in Temporal's UI at http://localhost:8233.

## Run it anywhere else

```bash
docker compose --profile evals up -d --build           # Temporal and a worker, beside the stack
docker compose exec evals switchyard-evals run /app/suites/smoke.jsonl \
  --models anthropic/claude-haiku-5-5,anthropic/claude-sonnet-5-5 --cap 1
docker compose exec evals switchyard-evals report <run id>
```

The worker needs `SWITCHYARD_EVALS_KEY`, a gateway key allowed to call the models under test. Without
Docker: `switchyard-evals worker` and `switchyard-evals run`, with `TEMPORAL_ADDRESS`,
`SWITCHYARD_EVALS_URL` and `SWITCHYARD_EVALS_KEY` set. `make eval-smoke` runs the CI check against the
Compose stack.

## Tested

`evals/tests` runs whole runs on a real Temporal dev server, with fake models: four models finish; the cap
stops new calls and the cut falls evenly across models; a call that fails for good is recorded and the run
goes on; a judge grades; and a worker killed with calls in flight is replaced by another that finishes the
run with every answer paid for once. CI also runs the smoke suite through the real gateway.

## Still to come in this phase

- A suite built from the samples Switchyard keeps from Ensemble's runs, a small page to grade about a
  hundred of them by hand, and the judge's agreement with those grades.
- Provider batch APIs, for suites big enough that half-price batch calls matter.
- Results in Cloud Storage and BigQuery arrive with the warehouse (Phase 4); for now they stay as Parquet
  in the run's folder.
