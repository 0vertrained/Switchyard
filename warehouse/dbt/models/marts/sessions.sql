-- One row per session a client named, such as an Ensemble run: how long, how much, on what.
select
    session,
    min(key_id) as key_id,
    min(ts) as started_at,
    max(ts) as last_request_at,
    {{ dbt.datediff('min(ts)', 'max(ts)', 'second') }} as seconds,
    count(*) as requests,
    {{ count_where("outcome = 'error'") }} as errors,
    {{ count_where('fell_back') }} as fell_back,
    count(distinct task) as tasks,
    count(distinct model) as models,
    sum(case when billed then input_tokens else 0 end) as input_tokens,
    sum(case when billed then output_tokens else 0 end) as output_tokens,
    sum(cost_usd) as cost_usd
from {{ ref('fct_requests') }}
where session <> ''
group by session
