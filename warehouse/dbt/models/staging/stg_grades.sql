-- Your grades, the latest for each answer of each suite: a later line grades it again.
with ranked as (
    select
        *,
        row_number() over (partition by suite, item_id order by line desc) as newest_first
    from {{ source('raw', 'grades') }}
)

select
    suite,
    item_id,
    score,
    graded_at
from ranked
where newest_first = 1
