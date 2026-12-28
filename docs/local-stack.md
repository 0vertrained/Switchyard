# The local stack

`make up` starts everything in Docker Compose. Every port is bound to `127.0.0.1`, and
the passwords and tokens are for a laptop only.

| Service | Address | What it is |
|---|---|---|
| gateway | <http://localhost:8080> | Switchyard, configured by `config/compose.yaml` |
| fake-a, fake-b | <http://localhost:9001>, <http://localhost:9002> | fake providers |
| postgres | `localhost:5432` | keys, ledger, audit log (user and password in `compose.yaml`) |
| grafana | <http://localhost:3000> | dashboard "Switchyard gateway" (anonymous view; admin password in `compose.yaml`) |
| prometheus | <http://localhost:9090> | scrapes the gateway every 5 s |
| jaeger | <http://localhost:16686> | traces, through the OpenTelemetry Collector |

The admin token is `local-admin-token` unless `SWITCHYARD_ADMIN_TOKEN` is set when you
run `make up`. That one is printed here for anyone to read, so it only works while the
gateway's port is bound to this machine. With `SWITCHYARD_BIND` set to an address other
machines can reach, the gateway starts only once `SWITCHYARD_ADMIN_TOKEN` and
`SWITCHYARD_METRICS_TOKEN` hold values of your own; put all three in `.env`, with
`openssl rand -hex 24` for each token. Prometheus picks up the metrics token by itself.

## Keys

```bash
ADMIN='Authorization: Bearer local-admin-token'

# create (the api_key in the answer is shown once)
curl -s -X POST localhost:8080/admin/keys -H "$ADMIN" -H 'Content-Type: application/json' \
  -d '{"name": "ensemble", "team": "agents", "rpm": 600, "daily_budget_usd": 5,
       "allowed_models": ["default", "backup"], "redact": true}'

curl -s localhost:8080/admin/keys -H "$ADMIN"                       # list
curl -s -X PATCH localhost:8080/admin/keys/<key_id> -H "$ADMIN" \
  -H 'Content-Type: application/json' -d '{"rpm": 120, "daily_budget_usd": null}'  # change limits
curl -s -X POST localhost:8080/admin/keys/<key_id>/revoke -H "$ADMIN" # revoke
curl -s localhost:8080/admin/audit -H "$ADMIN"                      # who changed what
```

A key's `allowed_models`, `rpm`, `daily_budget_usd` (`null` removes it), `sample_rate` and
`redact` can change after it is made, and each change is written to the audit log. Its
name, team and whether it is sensitive cannot: revoke it and make another.

Key options: `allowed_models` takes routes, `provider/model` names and wildcards such as
`fake-b/*`. `sensitive: true` turns off the response cache and the prompt hash for that
key. `redact: true` masks email addresses, phone numbers, US Social Security numbers and
card-like numbers before a request leaves the gateway. `sample_rate` (0 to 1) keeps that
share of the key's requests' content, redacted, for 30 days, for evaluation; it is 0
unless set, and a sensitive key cannot have it. [ensemble.md](ensemble.md#samples) has more.

## Spend by task and by session

Tag requests with `X-Switchyard-Task` (what the request is for) and
`X-Switchyard-Session` (the run, conversation or job it belongs to):

```bash
curl -s localhost:8080/admin/ledger/summary -H "$ADMIN"                 # today, by provider and model
curl -s localhost:8080/admin/ledger/tasks -H "$ADMIN"                   # today, by task
curl -s localhost:8080/admin/ledger/sessions -H "$ADMIN"                # today's sessions, newest first
curl -s localhost:8080/admin/ledger/sessions/run:42 -H "$ADMIN"         # one session, by task and model
```

Each takes `day=YYYY-MM-DD`, and all but the last take `key_id` (more than once for
several keys). Tokens and cost count what providers billed, so cache hits are left out.

## Requests

Send `"model": "default"` (fake-a, falling back to fake-b), `"model": "backup"`
(fake-b only) or a priced `provider/model` such as `fake-b/fake-small`. Tag requests with
an `X-Switchyard-Task` header to group them in the ledger.

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8080/v1", api_key="sk-sy-...")
reply = client.chat.completions.create(
    model="default",
    messages=[{"role": "user", "content": "hello"}],
    extra_headers={"X-Switchyard-Task": "smoke-test"},
)
```

## Breaking the fake providers

Each fake takes commands at `POST /control`:

```bash
curl -s -X POST localhost:9001/control -H 'Content-Type: application/json' -d '{"mode": "error"}'
```

| Setting | Effect |
|---|---|
| `"mode": "error"` with `"error_status": 503` | every request fails with that status |
| `"error_rate": 0.2` | a share of requests fails at random |
| `"mode": "hang"` | never answers |
| `"latency_ms": 800`, `"token_delay_ms": 50` | slow first byte, slow stream |
| `"drop_stream_after": 3` | streams stop after three chunks |
| `"report_usage": false` | no token counts, so the gateway estimates them |
| `"mode": "echo"` | answers with your last message, handy for checking redaction |
| `"reset": true` | back to normal |

`GET /usage` on a fake reports what it served, which is what the drill compares the
ledger against. `POST /usage/reset` zeroes it.

## Drills and load

```bash
make drill        # rate limit, failover during a 503 outage, ledger reconciliation
make drill-hang   # the same with the primary provider hanging
make load         # Locust at 100 requests/s for 2 minutes; set SWITCHYARD_API_KEY first
```

The drill resets the fakes' counters and assumes it is the only traffic while it runs.
Both drills write a JSON report next to the Makefile.

## Request logs

The gateway writes Parquet files to the `request-logs` volume every 60 seconds (or on
`POST /admin/flush`). To read them:

```bash
docker compose cp gateway:/data/request-logs ./request-logs
uv run python -c "
import pyarrow.dataset as ds
table = ds.dataset('request-logs', partitioning='hive').to_table()
print(table.num_rows, 'requests')
print(table.slice(table.num_rows - 3).select(['ts', 'route', 'provider', 'outcome', 'cost_usd']).to_pylist())
"
```

## Without Docker

```bash
make fake-a    # terminal 1
make fake-b    # terminal 2
make run       # terminal 3: the gateway with an in-memory store, config/local.yaml
```

The in-memory store keeps nothing across restarts. Set `SWITCHYARD_DATABASE_URL` to use
PostgreSQL instead.

## Settings

The gateway reads `SWITCHYARD_*` environment variables (see `config.py` for all of them):

| Variable | Default | Meaning |
|---|---|---|
| `SWITCHYARD_CONFIG_PATH` | `config/local.yaml` | providers, routes, prices |
| `SWITCHYARD_DATABASE_URL` | none (in-memory) | PostgreSQL connection string |
| `SWITCHYARD_ADMIN_TOKEN` | none (admin API off) | bearer token for `/admin` |
| `SWITCHYARD_METRICS_TOKEN` | none (open) | bearer token for `/metrics` |
| `SWITCHYARD_BIND` | none | where Compose publishes the port; beyond this machine, both tokens above must be your own |
| `SWITCHYARD_PROMPT_HASH_KEY` | none (plain SHA-256) | key for prompt hashes |
| `SWITCHYARD_MAX_CONCURRENCY` | 512 | requests in flight before 503 |
| `SWITCHYARD_MAX_REQUEST_BYTES` | 1000000 | largest request body |
| `SWITCHYARD_DEGRADED_GRACE_SECONDS` | 600 | how long cached keys work without the database |
| `SWITCHYARD_KEEPALIVE_SECONDS` | 75 | idle keep-alive; keep it above your load balancer's |
| `SWITCHYARD_SAMPLE_RETENTION_DAYS` | 30 | how long kept samples last |
| `SWITCHYARD_SAMPLE_MAX_CHARS` | 200000 | the most characters kept of a request's messages, or of its answer |
| `SWITCHYARD_TASK_LABEL_LIMIT` | 50 | task tags that get their own metric series; later ones count as `other` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | none (tracing off) | where to send traces |

`docker compose` also reads three of its own: `SWITCHYARD_CONFIG` picks a file in
`config/` (`compose.yaml` by default, `ensemble.yaml` for Ollama Cloud), `SWITCHYARD_BIND`
picks the address the gateway's port is bound to (`127.0.0.1` by default), and provider
keys such as `OLLAMA_API_KEY` and `OPENROUTER_API_KEY` are passed through to the gateway.
