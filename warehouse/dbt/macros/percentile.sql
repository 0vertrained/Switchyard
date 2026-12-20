{#- A continuous percentile of expr, nulls left out: exact on DuckDB, approximate (to 1%) on
    BigQuery, which has no exact percentile aggregate. -#}
{% macro percentile(expr, q) -%}
    {{ return(adapter.dispatch('percentile')(expr, q)) }}
{%- endmacro %}

{% macro default__percentile(expr, q) -%}
    quantile_cont({{ expr }}, {{ q }})
{%- endmacro %}

{% macro bigquery__percentile(expr, q) -%}
    approx_quantiles({{ expr }}, 100)[safe_offset({{ (q * 100) | int }})]
{%- endmacro %}
