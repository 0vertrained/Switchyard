-- Each model's score in each eval run, computed as the eval engine's summary computes it:
-- the mean of scored answers, and the share of them that passed. Unjudged answers are left out.
select
    runs.run_id,
    runs.suite,
    runs.grader,
    runs.judge_model,
    runs.batch,
    runs.finished_at,
    results.model,
    count(*) as items,
    {{ count_where('results.answered') }} as answered,
    {{ count_where("results.status = 'failed'") }} as failed,
    {{ count_where('results.unjudged') }} as unjudged,
    avg(results.score) as mean_score,
    avg(case when results.score is not null then case when results.passed then 1.0 else 0.0 end end) as pass_rate,
    sum(results.cost_usd) as answer_cost_usd,
    sum(results.judge_cost_usd) as judge_cost_usd,
    {{ share('sum(results.cost_usd)', count_where('results.answered')) }} as cost_per_answer,
    {{ percentile('results.latency_ms', 0.5) }} as p50_latency_ms
from {{ ref('stg_eval_results') }} as results
inner join {{ ref('stg_eval_runs') }} as runs on results.run_id = runs.run_id
group by
    runs.run_id,
    runs.suite,
    runs.grader,
    runs.judge_model,
    runs.batch,
    runs.finished_at,
    results.model
