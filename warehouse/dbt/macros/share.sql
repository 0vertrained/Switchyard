{#- part / whole as a fraction, or null when whole is zero. -#}
{% macro share(part, whole) -%}
    cast({{ part }} as {{ dbt.type_float() }}) / nullif({{ whole }}, 0)
{%- endmacro %}

{#- How many rows meet a condition, the same way on every warehouse. -#}
{% macro count_where(condition) -%}
    sum(case when {{ condition }} then 1 else 0 end)
{%- endmacro %}
