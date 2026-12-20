-- What a route's shadow policy would have done (Phase 5): for each day, the target the route
-- planned and the one the policy picked, how many requests went that way, and what they cost
-- beside what the policy's pick would have cost for the same tokens. Where planned and pick
-- are the same model, the policy agreed. Cache hits cost nothing either way and are left out.
select
    day,
    route,
    shadow_policy as policy,
    planned,
    shadow_target as pick,
    planned = shadow_target as agrees,
    count(*) as requests,
    {{ count_where("outcome = 'error'") }} as errors,
    sum(cost_usd) as cost_usd,
    sum(shadow_cost_usd) as pick_cost_usd,
    sum(cost_usd) - sum(shadow_cost_usd) as saving_usd
from {{ ref('fct_requests') }}
where shadow_policy <> '' and not cache_hit
group by day, route, shadow_policy, planned, shadow_target
