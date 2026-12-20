select
    run_id,
    suite,
    grader,
    coalesce(judge_model, '') as judge_model,
    models,
    cap_usd,
    spent_usd,
    stopped_at_cap,
    not_run,
    coalesce(batch, false) as batch,
    finished_at
from {{ source('raw', 'eval_runs') }}
