-- How each provider and model held up each day: errors, timeouts, fallbacks and speed.
-- A failed request is put down to the last target it tried.
select
    day,
    provider,
    model,
    count(*) as requests,
    {{ count_where("outcome = 'error'") }} as errors,
    {{ share(count_where("outcome = 'error'"), 'count(*)') }} as error_rate,
    {{ count_where("error_type like '%timeout%'") }} as timeouts,
    {{ count_where("fell_back and outcome = 'ok'") }} as answered_after_fallback,
    {{ percentile("case when outcome = 'ok' and not batched then latency_ms end", 0.5) }} as p50_latency_ms,
    {{ percentile("case when outcome = 'ok' and not batched then latency_ms end", 0.95) }} as p95_latency_ms,
    {{ percentile("case when outcome = 'ok' and stream then ttft_ms end", 0.5) }} as p50_ttft_ms
from {{ ref('fct_requests') }}
where not cache_hit
group by day, provider, model
