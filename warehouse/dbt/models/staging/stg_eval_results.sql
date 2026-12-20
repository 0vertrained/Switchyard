select
    run_id,
    suite,
    item_id,
    model,
    status,
    grader,
    score,
    passed,
    judge_score,
    coalesce(cost_usd, 0) as cost_usd,
    coalesce(judge_cost_usd, 0) as judge_cost_usd,
    input_tokens,
    output_tokens,
    latency_ms,
    answered_by,
    coalesce(error, '') as error,
    coalesce(judge_error, '') as judge_error,
    status = 'answered' as answered,
    -- Answered but not judged (a spent budget, a batch that expired): left out of the score,
    -- as the eval engine's own summary leaves it out.
    status = 'answered' and grader = 'judge' and judge_score is null as unjudged
from {{ source('raw', 'eval_results') }}
