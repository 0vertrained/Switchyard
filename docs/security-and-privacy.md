# Security and privacy in Phase 1

What the gateway does today, and what waits for later phases. The full threat model is
in the project plan.

## Keys and access

| Risk | Control | Where |
|---|---|---|
| Stolen key database | Only a salted SHA-256 of each 32-byte random secret is stored; the key is shown once | `keys.py` |
| Guessing keys | Secrets are 256-bit random; comparisons are constant-time | `keys.py` |
| Flood of made-up keys hitting the database | Missing-key lookups capped at about 50/s per replica, misses cached for 5 s | `keycache.py` |
| Database outage turning into open access | Fails closed: unknown keys get 503, cached keys work for a grace period only | `keycache.py`, ADR 4 |
| A key used beyond its purpose | Per-key model allowlist, rate limit and daily budget | `service.py` |
| Budget bypass through an unpriced model | Every route target must have a price; direct calls to unpriced models are refused | `config.py`, `service.py` |
| Admin API exposure | Off unless a token is set; constant-time token check | `admin.py` |
| Untraceable key changes | Key creation and revocation write their audit entry in the same transaction; the database refuses UPDATE, DELETE and TRUNCATE on the audit log | `store/schema.sql` |

## Requests

| Risk | Control |
|---|---|
| Oversized bodies | Requests over 1 MB are refused before parsing (413), also without a Content-Length |
| Overload | A cap on requests in flight (503 with `Retry-After`) |
| A hanging provider holding connections | Connect, first-token and total timeouts per provider; circuit breakers |
| One caller reading another's cached answer | Cache entries are keyed by the caller's key id; sensitive keys are never cached |
| Abuse of the ledger as a write amplifier | Refused requests (bad key, limits, unknown model) are counted in metrics, not written |

## Data kept

| What | Kept | Never kept |
|---|---|---|
| Ledger (PostgreSQL) and request log (Parquet) | Key id, team, task tag, route, provider, model, tokens, cost, timings, outcome | Prompt or response text |
| Prompt identity | A keyed hash (HMAC-SHA-256 with `SWITCHYARD_PROMPT_HASH_KEY`), so repeated prompts can be counted but a guessed prompt cannot be confirmed | The prompt |
| Content samples, for keys with `sample_rate` above 0 | That share of successful requests' messages and answers, redacted, for 30 days, in PostgreSQL only | Anything from a sensitive key; anything unredacted; anything in the Parquet logs |
| Sensitive keys (`sensitive: true`) | Metadata only | Prompt hash, cached responses, samples |
| Warehouse (DuckDB file, or BigQuery) | The request log's fields; eval scores, costs and timings; hand grades' scores | Prompt or response text; eval answers, references and judges' reasons; graders' notes; content samples |
| Metrics | Route, provider, model, outcome, reason | Key ids, teams, request ids |
| Traces | Request and upstream-call spans | Request bodies; the collector deletes any authorization header attributes |

For keys with `redact: true`, email addresses, phone numbers, US Social Security numbers
and card-like numbers are masked before the request leaves the gateway, and the same
masking runs on every sample before it is stored. This is a regular-expression pass for
common identifiers, not a full PII detector: the eval engine (Phase 3) runs a proper one
(Presidio) before any sample is shown to a judge. Samples can only be read through the
admin API, a key's samples can be deleted at once (`DELETE /admin/samples?key_id=`), and
that deletion is written to the audit log.

Batches (`POST /v1/batches`) keep no text at the gateway either: only each request's
caller id and prompt hash, and the results are read from the provider when asked for.
The provider does hold them: Anthropic keeps a batch's prompts and results for up to 29
days unless it is deleted, and batches are not eligible for zero data retention. The eval
engine deletes each batch once its judgments are saved; other callers should do the same
with `DELETE /v1/batches/{id}`, which the gateway allows only after the batch's cost is
counted. A batch can be read and deleted only with the key that sent it.

The warehouse (Phase 4) reads the request logs and eval results without changing them, and
drops every text column before it writes anything; a test checks that none of their text
arrives. On the Mac it is a DuckDB file in `data/warehouse` and nothing leaves the machine;
dbt's usage reporting is turned off. With BigQuery as the target, the same rows go to the
Google Cloud project named in `.env`, using a key you mount for the warehouse service.

## Supply chain and runtime

- Containers run as a non-root user; the runtime image holds the Python base, the
  installed virtual environment and the routing configs, and no build tools.
- Dependencies are locked (`uv.lock`) and installed with `--frozen`.
- GitHub Actions are pinned to commit SHAs, and the checkout does not keep credentials.
- In the local stack every port is bound to `127.0.0.1`.
- Provider API keys come from environment variables named in the config, never from
  the config file itself.

## Not yet

- TLS termination, network policy and Secret Manager arrive with the GKE deployment
  (Phase 6). Until then, run the gateway behind a TLS-terminating proxy.
- Rotating provider keys without a restart.
- A per-provider concurrency cap, so a hanging provider cannot take most of the
  gateway's in-flight slots.
- Proper PII detection for samples (Phase 3).
