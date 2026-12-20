-- Switchyard gateway schema. Applied at startup under an advisory lock, so replicas
-- starting together do not race. Every statement is safe to run more than once.

CREATE TABLE IF NOT EXISTS api_keys (
    key_id           text PRIMARY KEY,
    name             text NOT NULL,
    team             text NOT NULL,
    salt             text NOT NULL,
    secret_hash      text NOT NULL,
    allowed_models   text[] NOT NULL,
    rpm              integer NOT NULL CHECK (rpm > 0),
    daily_budget_usd numeric(14, 6),
    sensitive        boolean NOT NULL DEFAULT false,
    redact           boolean NOT NULL DEFAULT false,
    sample_rate      double precision NOT NULL DEFAULT 0
                     CHECK (sample_rate >= 0 AND sample_rate <= 1),
    created_at       timestamptz NOT NULL,
    revoked_at       timestamptz
);

-- Columns added after the first release. Each statement is a no-op on a fresh database.
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS sample_rate double precision NOT NULL DEFAULT 0
    CHECK (sample_rate >= 0 AND sample_rate <= 1);

-- One row per request: the cost ledger and the request log in one table.
-- No prompt or response text is ever stored here.
CREATE TABLE IF NOT EXISTS requests (
    request_id      text PRIMARY KEY,
    ts              timestamptz NOT NULL,
    day             date NOT NULL,
    key_id          text NOT NULL,
    team            text NOT NULL,
    task            text NOT NULL,
    route           text NOT NULL,
    provider        text NOT NULL,
    model           text NOT NULL,
    status          integer NOT NULL,
    outcome         text NOT NULL,
    stream          boolean NOT NULL,
    input_tokens    integer NOT NULL,
    output_tokens   integer NOT NULL,
    usage_estimated boolean NOT NULL,
    cost_usd        numeric(16, 8) NOT NULL,
    latency_ms      double precision NOT NULL,
    ttft_ms         double precision,
    upstream_ms     double precision,
    overhead_ms     double precision,
    cache_hit       boolean NOT NULL,
    fallbacks       integer NOT NULL,
    policy_version  text NOT NULL,
    prompt_hash     text NOT NULL,
    error_type      text,
    replica_id      text NOT NULL,
    session         text NOT NULL DEFAULT ''
);

ALTER TABLE requests ADD COLUMN IF NOT EXISTS session text NOT NULL DEFAULT '';
ALTER TABLE requests ADD COLUMN IF NOT EXISTS batch_id text NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS requests_day_key ON requests (day, key_id);
CREATE INDEX IF NOT EXISTS requests_session ON requests (session) WHERE session <> '';

-- Content kept for evaluation, only for keys that opt in, redacted before it gets here, and
-- deleted after the retention period. Nothing else in the gateway stores prompt text.
CREATE TABLE IF NOT EXISTS samples (
    request_id text PRIMARY KEY,
    ts         timestamptz NOT NULL,
    key_id     text NOT NULL,
    team       text NOT NULL,
    task       text NOT NULL,
    session    text NOT NULL,
    route      text NOT NULL,
    provider   text NOT NULL,
    model      text NOT NULL,
    outcome    text NOT NULL,
    messages   text NOT NULL,
    response   text NOT NULL,
    redactions integer NOT NULL,
    truncated  boolean NOT NULL
);

CREATE INDEX IF NOT EXISTS samples_ts ON samples (ts);
CREATE INDEX IF NOT EXISTS samples_key_task ON samples (key_id, task);

CREATE TABLE IF NOT EXISTS audit_log (
    id     bigserial PRIMARY KEY,
    at     timestamptz NOT NULL DEFAULT now(),
    actor  text NOT NULL,
    action text NOT NULL,
    target text NOT NULL,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb
);

-- The audit log is append-only: the database itself refuses edits and deletes.
CREATE OR REPLACE FUNCTION audit_log_is_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only';
END
$$;

DROP TRIGGER IF EXISTS audit_log_no_update_delete ON audit_log;
CREATE TRIGGER audit_log_no_update_delete
    BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_is_append_only();

DROP TRIGGER IF EXISTS audit_log_no_truncate ON audit_log;
CREATE TRIGGER audit_log_no_truncate
    BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION audit_log_is_append_only();

CREATE TABLE IF NOT EXISTS replicas (
    replica_id text PRIMARY KEY,
    last_seen  timestamptz NOT NULL
);

-- Batches sent to a provider's batch API, kept until their results are counted. No prompt or
-- response text: items holds each request's caller id and prompt hash, in the order sent.
CREATE TABLE IF NOT EXISTS batches (
    batch_id          text PRIMARY KEY,
    ts                timestamptz NOT NULL,
    key_id            text NOT NULL,
    team              text NOT NULL,
    task              text NOT NULL,
    session           text NOT NULL,
    route             text NOT NULL,
    provider          text NOT NULL,
    model             text NOT NULL,
    provider_batch_id text NOT NULL,
    idempotency_key   text NOT NULL DEFAULT '',
    items             jsonb NOT NULL,
    estimate_usd      numeric(16, 8) NOT NULL,
    status            text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'accounted')),
    cost_usd          numeric(16, 8) NOT NULL DEFAULT 0,
    accounted_at      timestamptz,
    deleted           boolean NOT NULL DEFAULT false
);

CREATE INDEX IF NOT EXISTS batches_open ON batches (key_id) WHERE status = 'open';
CREATE UNIQUE INDEX IF NOT EXISTS batches_idempotency
    ON batches (key_id, idempotency_key) WHERE idempotency_key <> '';
