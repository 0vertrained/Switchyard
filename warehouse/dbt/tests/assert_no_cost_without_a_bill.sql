-- A request no provider billed (an error, a cache hit) cost nothing.
select request_id, outcome, cache_hit, cost_usd
from {{ ref('fct_requests') }}
where not billed and cost_usd <> 0
