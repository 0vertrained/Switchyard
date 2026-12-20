-- The ledger in the warehouse: one row per request, no prompt or answer text.
{{ config(
    partition_by={'field': 'day', 'data_type': 'date'} if target.type == 'bigquery' else none,
    cluster_by=['task', 'model'] if target.type == 'bigquery' else none,
) }}

select * from {{ ref('stg_requests') }}
