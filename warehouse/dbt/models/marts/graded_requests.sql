-- Requests from real traffic with a settled grade beside what they cost: what the learned
-- router (Phase 5) learns from. A grade is settled as the eval panel settles it: where two
-- judges agree (less than two points apart and on the same side of the pass line, 4), their
-- mean; where they disagree, your hand grade; otherwise not yet. With fewer than two judges,
-- only a hand grade settles it.
with per_request as (
    select
        request_id,
        {{ count_where("grader_kind = 'judge'") }} as judges,
        avg(case when grader_kind = 'judge' then cast(score as {{ dbt.type_float() }}) end) as judge_mean,
        min(case when grader_kind = 'judge' then score end) as judge_min,
        max(case when grader_kind = 'judge' then score end) as judge_max,
        max(case when grader_kind = 'hand' then score end) as hand_score
    from {{ ref('request_grades') }}
    group by request_id
),

settled as (
    select
        *,
        judges >= 2 and (judge_max - judge_min >= 2 or (judge_min < 4 and judge_max >= 4)) as disputed
    from per_request
),

scored as (
    select
        *,
        case
            when judges >= 2 and not disputed then judge_mean
            else cast(hand_score as {{ dbt.type_float() }})
        end as final_score
    from settled
)

select
    requests.request_id,
    requests.day,
    requests.task,
    requests.provider,
    requests.model,
    requests.route,
    requests.session,
    requests.input_tokens,
    requests.output_tokens,
    requests.cost_usd,
    requests.latency_ms,
    requests.fell_back,
    scored.judges,
    scored.judge_mean,
    scored.judge_min,
    scored.judge_max,
    scored.hand_score,
    scored.disputed,
    scored.final_score,
    (scored.final_score - 1) / 4 as score,
    scored.final_score >= 4 as passed
from scored
inner join {{ ref('fct_requests') }} as requests on scored.request_id = requests.request_id
