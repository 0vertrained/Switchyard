-- One row per request. A request-log file can hold a request a second time when the gateway
-- wrote part of a flush, failed, and wrote it all again, so the newest copy is kept.
with ranked as (
    select
        *,
        row_number() over (
            partition by request_id order by _loaded_at desc, _file desc
        ) as copy_number
    from {{ source('raw', 'requests') }}
)

select
    request_id,
    ts,
    cast(ts as date) as day,
    {{ dbt.date_trunc('hour', 'ts') }} as hour,
    key_id,
    team,
    task,
    coalesce(session, '') as session,
    route,
    provider,
    model,
    status,
    outcome,
    stream,
    input_tokens,
    output_tokens,
    usage_estimated,
    cost_usd,
    latency_ms,
    ttft_ms,
    upstream_ms,
    overhead_ms,
    cache_hit,
    fallbacks,
    policy_version,
    prompt_hash,
    error_type,
    replica_id,
    coalesce(batch_id, '') as batch_id,
    coalesce(batch_id, '') <> '' as batched,
    -- Phase 5: the canary arm and the policy that routed the request, the target planned first,
    -- and the shadow policy's pick with what it would have cost. Empty in older logs.
    coalesce(arm, '') as arm,
    coalesce(policy, '') as policy,
    coalesce(planned, '') as planned,
    coalesce(shadow_policy, '') as shadow_policy,
    coalesce(shadow_target, '') as shadow_target,
    shadow_cost_usd,
    -- What a provider charged for, as the gateway's own usage summary counts it: every
    -- request a provider answered, streams cut short included, but not cache hits or errors.
    outcome <> 'error' and not cache_hit as billed,
    fallbacks > 0 as fell_back,
    _file as source_file
from ranked
where copy_number = 1
