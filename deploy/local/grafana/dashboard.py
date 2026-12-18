"""Writes the Grafana dashboard for the local stack: dashboards/switchyard-gateway.json.

    uv run python deploy/local/grafana/dashboard.py

Edit the panels here rather than in the JSON, then run it again.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DS = {"type": "prometheus", "uid": "prometheus"}


def timeseries(
    title: str,
    queries: list[tuple[str, str]],
    unit: str,
    x: int,
    y: int,
    stack: bool = False,
    w: int = 12,
    h: int = 8,
) -> dict[str, Any]:
    custom: dict[str, Any] = {
        "lineWidth": 2,
        "fillOpacity": 40 if stack else 10,
        "showPoints": "never",
    }
    if stack:
        custom["stacking"] = {"mode": "normal", "group": "A"}
    return {
        "type": "timeseries",
        "title": title,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "fieldConfig": {"defaults": {"unit": unit, "custom": custom}, "overrides": []},
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom"},
            "tooltip": {"mode": "multi"},
        },
        "targets": [
            {"datasource": DS, "expr": expr, "legendFormat": legend, "refId": chr(65 + i)}
            for i, (expr, legend) in enumerate(queries)
        ],
    }


def stat(
    title: str,
    expr: str,
    unit: str,
    x: int,
    y: int,
    steps: list[dict[str, Any]] | None = None,
    decimals: int | None = None,
) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "unit": unit,
        "thresholds": {"mode": "absolute", "steps": steps or [{"color": "green", "value": None}]},
    }
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "type": "stat",
        "title": title,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": 6, "h": 4},
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"]},
            "colorMode": "value",
            "graphMode": "area",
        },
        "targets": [{"datasource": DS, "expr": expr, "refId": "A"}],
    }


def row(title: str, y: int) -> dict[str, Any]:
    return {
        "type": "row",
        "title": title,
        "collapsed": False,
        "gridPos": {"x": 0, "y": y, "w": 24, "h": 1},
        "panels": [],
    }


def quantile(q: float, metric: str, by: str = "") -> str:
    group = f"le, {by}" if by else "le"
    return f"histogram_quantile({q}, sum by ({group}) (rate({metric}_bucket[5m])))"


GREEN = {"color": "green", "value": None}

panels = [
    row("Health", 0),
    stat("Requests per second", "sum(rate(switchyard_requests_total[1m]))", "reqps", 0, 1),
    stat(
        "Failed requests (5m)",
        'sum(rate(switchyard_requests_total{outcome!="ok"}[5m])) '
        "/ clamp_min(sum(rate(switchyard_requests_total[5m])), 1e-9)",
        "percentunit",
        6,
        1,
        [GREEN, {"color": "orange", "value": 0.001}, {"color": "red", "value": 0.01}],
        2,
    ),
    stat(
        "p95 gateway overhead (5m)",
        quantile(0.95, "switchyard_gateway_overhead_seconds"),
        "s",
        12,
        1,
        [GREEN, {"color": "orange", "value": 0.03}, {"color": "red", "value": 0.05}],
    ),
    stat(
        "Key store degraded",
        "max(switchyard_degraded)",
        "none",
        18,
        1,
        [GREEN, {"color": "red", "value": 1}],
    ),
    timeseries(
        "Requests by outcome",
        [("sum by (outcome) (rate(switchyard_requests_total[1m]))", "{{outcome}}")],
        "reqps",
        0,
        5,
        stack=True,
    ),
    timeseries(
        "Requests by provider",
        [("sum by (provider) (rate(switchyard_requests_total[1m]))", "{{provider}}")],
        "reqps",
        12,
        5,
        stack=True,
    ),
    timeseries(
        "p50 / p95 / p99 latency",
        [
            (quantile(q, "switchyard_request_duration_seconds"), f"p{int(q * 100)}")
            for q in (0.5, 0.95, 0.99)
        ],
        "s",
        0,
        13,
    ),
    timeseries(
        "p95 gateway overhead",
        [(quantile(0.95, "switchyard_gateway_overhead_seconds"), "p95 overhead")],
        "s",
        12,
        13,
    ),
    row("Failures and fallback", 21),
    timeseries(
        "Upstream errors by provider and kind",
        [
            (
                "sum by (provider, kind) (rate(switchyard_upstream_errors_total[1m]))",
                "{{provider}} {{kind}}",
            )
        ],
        "short",
        0,
        22,
    ),
    timeseries(
        "Fallbacks by route",
        [("sum by (route) (rate(switchyard_fallbacks_total[1m]))", "{{route}}")],
        "short",
        12,
        22,
    ),
    timeseries(
        "Circuit open (1 = open)",
        [("max by (provider) (switchyard_circuit_open)", "{{provider}}")],
        "none",
        0,
        30,
    ),
    timeseries(
        "Refused before a provider, by reason",
        [("sum by (reason) (rate(switchyard_rejected_total[1m]))", "{{reason}}")],
        "short",
        12,
        30,
        stack=True,
    ),
    row("By task (X-Switchyard-Task, such as an agent's role and artifact)", 38),
    timeseries(
        "Requests by task",
        [("sum by (task) (rate(switchyard_task_requests_total[5m]))", "{{task}}")],
        "reqps",
        0,
        39,
        stack=True,
    ),
    timeseries(
        "p95 latency by task",
        [(quantile(0.95, "switchyard_task_request_duration_seconds", "task"), "{{task}}")],
        "s",
        12,
        39,
    ),
    timeseries(
        "Spend by task, last 24 hours (USD)",
        [("sum by (task) (increase(switchyard_task_cost_usd_total[24h]))", "{{task}}")],
        "currencyUSD",
        0,
        47,
    ),
    timeseries(
        "Tokens per second by task",
        [("sum by (task) (rate(switchyard_task_tokens_total[5m]))", "{{task}}")],
        "short",
        12,
        47,
        stack=True,
    ),
    row("Spend and tokens", 55),
    timeseries(
        "Spend rate by model (USD per hour)",
        [
            (
                "sum by (provider, model) (rate(switchyard_cost_usd_total[5m])) * 3600",
                "{{provider}}/{{model}}",
            )
        ],
        "currencyUSD",
        0,
        56,
    ),
    timeseries(
        "Tokens per second",
        [("sum by (direction) (rate(switchyard_tokens_total[1m]))", "{{direction}}")],
        "short",
        12,
        56,
    ),
    timeseries(
        "Ledger queue, cache hits and samples kept",
        [
            ("max(switchyard_ledger_queue)", "records waiting to be written"),
            ("sum(rate(switchyard_cache_hits_total[1m]))", "cache hits per second"),
            ("sum(rate(switchyard_samples_kept_total[5m]))", "samples kept per second"),
        ],
        "short",
        0,
        64,
    ),
    timeseries(
        "In flight and live replicas",
        [
            ("sum(switchyard_inflight_requests)", "in flight"),
            ("max(switchyard_live_replicas)", "live replicas"),
        ],
        "short",
        12,
        64,
    ),
]
for number, panel in enumerate(panels, start=1):
    panel["id"] = number

dashboard = {
    "uid": "switchyard-gateway",
    "title": "Switchyard gateway",
    "tags": ["switchyard"],
    "timezone": "browser",
    "schemaVersion": 39,
    "version": 2,
    "refresh": "10s",
    "time": {"from": "now-30m", "to": "now"},
    "editable": True,
    "panels": panels,
    "templating": {"list": []},
    "annotations": {"list": []},
}

out = Path(__file__).parent / "dashboards" / "switchyard-gateway.json"
out.write_text(json.dumps(dashboard, indent=2) + "\n")
print(f"wrote {out} with {len(panels)} panels")
