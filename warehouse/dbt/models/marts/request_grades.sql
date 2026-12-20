-- Every grade a request sampled from real traffic has had, on the 1 to 5 scale: each judge's
-- latest score of its recorded answer, and your latest hand grade (unless that was a skip). A sampled suite's items
-- are named by the request they were sampled from, which is what ties a grade to a request.
with judged as (
    select
        results.item_id as request_id,
        runs.suite,
        'judge' as grader_kind,
        runs.judge_model as grader,
        results.judge_score as score,
        runs.run_id,
        runs.finished_at as graded_at,
        row_number() over (
            partition by results.item_id, runs.judge_model
            order by runs.finished_at desc, runs.run_id desc
        ) as newest_first
    from {{ ref('stg_eval_results') }} as results
    inner join {{ ref('stg_eval_runs') }} as runs on results.run_id = runs.run_id
    where results.model = 'recorded' and results.grader = 'judge' and results.judge_score is not null
),

by_hand as (
    select
        item_id as request_id,
        suite,
        'hand' as grader_kind,
        'hand' as grader,
        score,
        cast(null as {{ dbt.type_string() }}) as run_id,
        graded_at,
        row_number() over (partition by item_id order by graded_at desc, suite desc) as newest_first
    from {{ ref('stg_grades') }}
)

select request_id, suite, grader_kind, grader, score, run_id, graded_at
from judged
where newest_first = 1

union all

select request_id, suite, grader_kind, grader, score, run_id, graded_at
from by_hand
where newest_first = 1 and score is not null
