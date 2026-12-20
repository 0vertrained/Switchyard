-- How a route's canary did beside the rest of its traffic each day (Phase 5), on the numbers its
-- guard watches: the share of requests that failed on the gateway's side, median latency and
-- cost a request. A request a canary's pick failed and the route's own targets answered counts
-- as answered, and as a fallback.
select
    day,
    route,
    arm,
    max(policy) as policy,
    count(*) as requests,
    {{ count_where('status >= 500') }} as failed,
    {{ share(count_where('status >= 500'), 'count(*)') }} as failure_rate,
    {{ share(count_where('fell_back'), 'count(*)') }} as fallback_rate,
    {{ percentile("case when outcome = 'ok' and not batched then latency_ms end", 0.5) }} as p50_latency_ms,
    {{ percentile("case when outcome = 'ok' and not batched then latency_ms end", 0.95) }} as p95_latency_ms,
    sum(cost_usd) as cost_usd,
    {{ share('sum(cost_usd)', 'count(*)') }} as cost_per_request_usd
from {{ ref('fct_requests') }}
where arm <> '' and not cache_hit
group by day, route, arm
