-- What each key spent each day, on each model. Tokens are what providers billed.
select
    day,
    key_id,
    team,
    provider,
    model,
    count(*) as requests,
    {{ count_where('billed') }} as billed_requests,
    {{ count_where("outcome = 'error'") }} as errors,
    {{ count_where('cache_hit') }} as cache_hits,
    {{ count_where('batched') }} as batched_requests,
    sum(case when billed then input_tokens else 0 end) as input_tokens,
    sum(case when billed then output_tokens else 0 end) as output_tokens,
    sum(cost_usd) as cost_usd
from {{ ref('fct_requests') }}
group by day, key_id, team, provider, model
