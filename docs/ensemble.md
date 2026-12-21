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

If Ensemble runs on its own server on your Tailscale network, as its deploy guide sets it up, and you keep
Switchyard on a Mac, skip to [On a Mac, for Ensemble's server](#on-a-mac-for-ensembles-server): one script
does all three steps below. These are the steps by hand, for anywhere else.

### 1. Start Switchyard in front of Ollama Cloud

`config/ensemble.yaml` routes `ensemble` to Claude Haiku 5.5 through Anthropic's API, with Ollama Cloud's
`deepseek-v4.1-flash` behind it, and timeouts long enough for a model that reasons before it answers. On 142
of Ensemble's own prompts graded by two judges, Haiku's answers passed 91% and those of `gemma4:31b`,
Ensemble's default model, 45%, at about $0.0035 and $0.0017 a call (docs/evals.md). When Anthropic cannot
answer, or `ANTHROPIC_API_KEY` is not set, the route answers from Ollama. Until December 21, 2026 the route
tried `gemma4:31b` first and Haiku behind it; `deepseek-v4.1-flash`, a coding model at $0.30 in and $1.20
out, then replaced Gemma. Graded after, it passed 65% of the prompts it answered to Haiku's 94% and Gemma's
43%, and asked to call tools on 54 of the 142 rather than answer (docs/router.md).

```bash
SWITCHYARD_CONFIG=ensemble.yaml OLLAMA_API_KEY=your-ollama-key make up
```

Both services bill per token. `config/ensemble.yaml` holds their published rates, so the ledger shows
dollars and a dollar budget can stop spending; check them now and then.

If Ensemble runs on another machine, Switchyard has to be reachable from there. On a Tailscale network,
share it with [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve) as a TCP forward,
as the Mac setup below does, rather than binding the port to the Tailscale address (`SWITCHYARD_BIND`), which
fails when Docker starts before Tailscale. Serve's HTTP mode could share `/v1` alone, but it finds its
handler by the name a caller used, and a caller that does not use Tailscale's DNS calls by address.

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

## On a Mac, for Ensemble's server

Ensemble's deploy guide puts it on a small server that only your devices can reach, over Tailscale. To keep
Switchyard on your Mac instead of beside it, run this in Terminal on the Mac. It needs Docker Desktop and the
Tailscale app, signed in, and no git:

```bash
mkdir -p ~/Switchyard && curl -fsSL https://github.com/0vertrained/Switchyard/archive/refs/heads/main.tar.gz | tar -xz --strip-components=1 -C ~/Switchyard && bash ~/Switchyard/deploy/mac/setup.sh
```

[`deploy/mac/setup.sh`](../deploy/mac/setup.sh) then:

1. checks for Docker Desktop and Tailscale, and that its ports are free;
2. writes `~/Switchyard/.env`, readable by your account alone, with random admin and hashing keys, the
   Ollama key (make a new one for this Mac, so it can be revoked alone) and, if you give one, an Anthropic
   key for the fallback to Claude; it asks for keys without showing them;
3. builds and starts the stack with `config/ensemble.yaml`, set to come back by itself after a restart, with
   the database and the fake providers closed to the Mac ([`compose.mac.yaml`](../deploy/mac/compose.mac.yaml));
4. sends one short request through the gateway, with a key made for that and revoked after, and says
   which model answered it: Claude, if Ollama could not;
5. shares the gateway with your tailnet through Tailscale Serve, at `http://<the Mac's Tailscale
   address>:8080/v1`;
6. the first time, makes Ensemble's key: the route `ensemble` only, at most $5 a day, and a fifth of its
   calls kept for grading, redacted, for 30 days;
7. offers to let Ensemble's server reach the Mac, and checks that it can (below);
8. prints the three settings left to make in Ensemble.

Run the same line again to update. The code is refreshed; `.env` and the ledger are kept. `--new-key`
replaces Ensemble's key, and `--ollama-key` and `--anthropic-key` ask for those keys again.

To see whether it all works, at any time:

```bash
bash ~/Switchyard/deploy/mac/check.sh
```

It changes nothing. It checks the stack, the gateway, Tailscale Serve, Ensemble's key, and the calls Ensemble
has made through Switchyard since yesterday, by session and by role. If there are none, it offers to check
from Ensemble's server, over Tailscale SSH, that the server can reach the Mac.

### The one connection it opens

Ensemble's server refuses to start connections to your devices: its firewall denies everything outbound on
Tailscale. To call Switchyard it needs one exception, which the script offers to add over Tailscale SSH, or
which you can add yourself on the server:

```bash
ufw insert 1 allow out on tailscale0 to <the Mac's Tailscale address> port 8080 proto tcp
```

That opens one address and one port: Switchyard's. Calls there need a key, and the admin API needs the
admin token, which never leaves the Mac's `.env`; only the health checks and the metrics page answer without
one. The dashboards are not shared. The script checks this from the server: `/v1/models` and `/admin/keys`
must both answer 401. Ensemble's key is kept in its settings on the server, which runs' commands and tool
servers cannot read, and spends at most $5 a day. To close the connection again:
`ufw delete allow out on tailscale0 to <address> port 8080 proto tcp`.

### In Ensemble

In **Settings**:

1. **Other model services** → **Switchyard**, with the address and the key the script printed.
2. **Models**: `switchyard/ensemble` for the model that designs, writes and checks code. The lighter roles
   and the aide use it too while their own fields are empty.
3. **Backup models**: the Ollama model you use now, such as `gemma4:31b`.

The backup matters because a Mac sleeps. While it does, Ensemble's call to Switchyard fails, the backup
answers, and Ensemble leaves Switchyard alone for five minutes before it tries again. Those calls are not in
Switchyard's ledger; everything else is.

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
