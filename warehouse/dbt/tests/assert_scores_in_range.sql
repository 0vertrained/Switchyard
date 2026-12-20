-- Scores are 0 to 1, judges' and hand grades 1 to 5.
select 'eval score' as what, run_id as id from {{ ref('stg_eval_results') }}
where score < 0 or score > 1 or judge_score < 1 or judge_score > 5
union all
select 'grade', item_id from {{ ref('stg_grades') }}
where score < 1 or score > 5
