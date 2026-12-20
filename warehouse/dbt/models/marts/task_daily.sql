-- What each task (an agent role, a suite) cost each day, and how fast it was answered.
-- Latency is of requests a provider answered then and there: not cache hits, not batches.
select
    day,
    task,
    count(*) as requests,
    {{ count_where("outcome = 'error'") }} as errors,
    {{ share(count_where("outcome = 'error'"), 'count(*)') }} as error_rate,
    {{ count_where('fell_back') }} as fell_back,
    {{ count_where('cache_hit') }} as cache_hits,
    sum(case when billed then input_tokens else 0 end) as input_tokens,
    sum(case when billed then output_tokens else 0 end) as output_tokens,
    sum(cost_usd) as cost_usd,
    {{ share('sum(cost_usd)', count_where('billed')) }} as cost_per_billed_request,
    {{ percentile("case when outcome = 'ok' and not cache_hit and not batched then latency_ms end", 0.5) }} as p50_latency_ms,
    {{ percentile("case when outcome = 'ok' and not cache_hit and not batched then latency_ms end", 0.95) }} as p95_latency_ms
from {{ ref('fct_requests') }}
group by day, task
