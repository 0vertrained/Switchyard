# Ensemble on Switchyard

[Ensemble](https://github.com/0vertrained/Ensemble) runs a team of AI agents (product owner, architect,
developers, reviewer, QA and more) through a real software job. Phase 2 puts its model calls through
Switchyard, so the gateway sees real agent traffic from here on: the warehouse, the eval engine and the
router all learn from it.

## What each call tells the gateway

Ensemble has a model service of its own kind for Switchyard. It speaks the OpenAI API like any other, and
adds two headers to every call:

| Header | Example | Meaning |
|---|---|---|
| `X-Switchyard-Task` | `ensemble.developer.change_set` | the app, the role that made the call, and the artifact it asked for |
| `X-Switchyard-Session` | `run:20261218173012-a1b2c3` | the run the call belongs to; a conversation with the aide is `chat:<id>` |

A run that is continued after a restart keeps its id, so its calls stay in one session. Neither header
carries anything secret. Any client can send them; Ensemble is just the first.

## What you get from it

- **What a run cost, and where.** `GET /admin/ledger/sessions/run:<id>` gives the run's calls, billed
  tokens, cost, latency and fallbacks, in total and for each role and artifact. `GET /admin/ledger/sessions`
  lists the day's runs, newest first, and `GET /admin/ledger/tasks` sums the day by task across runs.
- **Per-role dashboards.** Grafana's "By task" row shows requests, p95 latency, spend and tokens for each
  task tag. The first 50 tags get their own series and later ones count as `other`
  (`SWITCHYARD_TASK_LABEL_LIMIT`), so a client that invents tags cannot flood Prometheus.
- **Fallback the run never sees.** When a provider fails, the gateway moves the call to the route's next
  target before the first token, and Ensemble's own retry and backup logic is left for real outages.
- **A budget that holds.** A daily budget on Ensemble's key stops spending at the gateway. Ensemble reports
  a spent budget plainly and does not retry it, since retrying cannot help.
- **Material for evaluations.** A key can keep a sample of its calls' content for the eval engine (Phase 3)
  to grade. See [Samples](#samples).

## Set it up

### 1. Start Switchyard in front of Ollama Cloud

`config/ensemble.yaml` routes `ensemble` to Ollama Cloud's `gemma4:31b`, Ensemble's default model, with
timeouts long enough for a model that reasons before it answers.

```bash
SWITCHYARD_CONFIG=ensemble.yaml OLLAMA_API_KEY=your-ollama-key make up
```

Ollama bills per token: put your plan's rates in `config/ensemble.yaml` so the ledger shows dollars and
a dollar budget can stop spending. Until then it counts tokens and records $0.

If Ensemble runs on another machine, such as its own server on your Tailscale network, Switchyard has to
be reachable from there. Run it on a machine in the same Tailscale network and start it with
`SWITCHYARD_BIND` set to that machine's Tailscale address (for example `100.101.102.103`). Then only your
own devices can reach it, as with Ensemble itself.

### 2. Make a key for Ensemble

```bash
curl -s -X POST localhost:8080/admin/keys \
  -H 'Authorization: Bearer local-admin-token' -H 'Content-Type: application/json' \
  -d '{"name": "ensemble", "team": "agents", "allowed_models": ["ensemble"],
       "daily_budget_usd": 5, "sample_rate": 0.2}'
```

The answer holds the key, shown once. `sample_rate` is optional; leave it out to keep no content.

### 3. Point Ensemble at it

Either in the app: **Settings** → **Other model services** → **Switchyard**, with the address
`http://<where-switchyard-runs>:8080/v1` and the key. Or where the app is started:

```bash
SWITCHYARD_URL=http://localhost:8080/v1 SWITCHYARD_API_KEY=sk-sy-... node packages/cli/dist/main.js ui
```

Then choose `switchyard/ensemble` as the team's model under **Settings** → **Models**, or as a backup for
the model you use now. A route name is all Ensemble needs to know: which models stand behind it is
Switchyard's config.

## Samples

Prompts are the most sensitive thing the gateway handles, so it keeps no prompt or response text unless a
key opts in with `sample_rate` (0 to 1). For those keys:

- the chosen share of successful requests is kept: the request's messages as JSON, and the answer;
- email addresses, phone numbers, US Social Security numbers and card-like numbers are masked before
  anything is stored, and each part is cut at 200,000 characters (`SWITCHYARD_SAMPLE_MAX_CHARS`);
- samples are deleted after 30 days (`SWITCHYARD_SAMPLE_RETENTION_DAYS`), checked every hour;
- a key marked `sensitive` can never keep samples, and the admin API refuses to turn them on for one.

```bash
curl -s 'localhost:8080/admin/samples?key_id=<id>&task=ensemble.reviewer.review' -H "$ADMIN"
curl -s -X PATCH localhost:8080/admin/keys/<id> -H "$ADMIN" -H 'Content-Type: application/json' \
  -d '{"sample_rate": 0}'                                         # stop keeping more
curl -s -X DELETE 'localhost:8080/admin/samples?key_id=<id>' -H "$ADMIN"  # delete what was kept
```

The masking is a regular-expression pass for common identifiers, not a full PII detector. The eval engine
runs a proper one (Presidio) before any sample is shown to a judge.

## Rehearse it without a model

Ensemble's repository has a rehearsal that runs its real tools proof through Switchyard, with a stand-in
that plays every seat of the team from a script, so it needs no model and no key:

```bash
# in Switchyard
SWITCHYARD_CONFIG_PATH=/path/to/ensemble/scripts/proof/switchyard-rehearsal.yaml \
SWITCHYARD_ADMIN_TOKEN=rehearsal make run

# in Ensemble, once it is built (npm run build && npm run build:web)
SWITCHYARD_URL=http://127.0.0.1:8080/v1 SWITCHYARD_ADMIN_TOKEN=rehearsal \
  node scripts/proof/rehearse-switchyard.mjs
```

The stand-in's first service goes down for three calls part-way through the run. The rehearsal passes only
if the run still succeeds without switching models itself, and the gateway's ledger matches the run's own
log call for call and token for token. In Ensemble it is also a workflow you can start from the Actions
tab: **Rehearse a run through Switchyard**.

What it showed on December 18, 2026:

| Check | Result |
|---|---|
| The tools proof, every call through the gateway | passed |
| Replies in the run's log vs. requests in the ledger | 11 and 11 |
| Tokens in the run's log vs. the ledger | 18,936 in and 1,250 out, both |
| Calls moved to the backup service | 9, with no model switch in the run |
| Roles and artifacts recorded | product owner, architect, tech lead, developer, reviewer, QA, security, release |
| Samples kept by a key with `sample_rate: 1` | 11, one per call |
