{#- part / whole as a fraction, or null when whole is zero. In 64 bits on every warehouse:
    DuckDB's float is 32, which clips a cost per request to seven digits. -#}
{% macro share(part, whole) -%}
    cast({{ part }} as {{ 'double' if target.type == 'duckdb' else dbt.type_float() }}) / nullif({{ whole }}, 0)
{%- endmacro %}

{#- How many rows meet a condition, the same way on every warehouse. -#}
{% macro count_where(condition) -%}
    sum(case when {{ condition }} then 1 else 0 end)
{%- endmacro %}
