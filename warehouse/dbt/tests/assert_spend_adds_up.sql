-- The daily rollup holds every cent the requests do.
with by_day as (
    select day, sum(cost_usd) as cost_usd from {{ ref('fct_requests') }} group by day
),

rolled_up as (
    select day, sum(cost_usd) as cost_usd from {{ ref('daily_spend') }} group by day
)

select by_day.day, by_day.cost_usd, rolled_up.cost_usd as rolled_up_cost_usd
from by_day
left join rolled_up on by_day.day = rolled_up.day
where rolled_up.day is null or abs(by_day.cost_usd - rolled_up.cost_usd) > 0.000001
