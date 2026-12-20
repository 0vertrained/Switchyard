-- For each task, how well each model did on it and what it cost: the table a router reads.
select
    task,
    provider,
    model,
    count(*) as graded_requests,
    {{ count_where('final_score is not null') }} as settled,
    avg(score) as mean_score,
    avg(case when final_score is not null then case when passed then 1.0 else 0.0 end end) as pass_rate,
    avg(cost_usd) as mean_cost_usd,
    {{ percentile('latency_ms', 0.5) }} as p50_latency_ms
from {{ ref('graded_requests') }}
group by task, provider, model
