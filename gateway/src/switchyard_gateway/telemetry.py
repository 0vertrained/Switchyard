"""Prometheus metrics and OpenTelemetry tracing.

Metric labels stay low-cardinality on purpose: route, provider, model, outcome. Key ids,
teams and request ids never become labels. Per-key and per-team numbers come from the
ledger and the warehouse instead, which are built for that.

Tracing is off unless OTEL_EXPORTER_OTLP_ENDPOINT is set.
"""

from __future__ import annotations

import logging
import os

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

log = logging.getLogger(__name__)

_LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120, 300)
_OVERHEAD_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1)


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        r = self.registry
        self.requests = Counter(
            "switchyard_requests_total",
            "Requests that passed admission, by where they went and how they ended.",
            ["route", "provider", "model", "outcome"],
            registry=r,
        )
        self.sli_requests = Counter(
            "switchyard_sli_requests_total",
            "Requests counted for the availability objective (docs/slos.md): good if answered, "
            "bad if the gateway or a provider failed them. Client errors and cancels: neither.",
            ["route", "result"],
            registry=r,
        )
        self.rejected = Counter(
            "switchyard_rejected_total",
            "Requests refused before reaching a provider.",
            ["reason"],
            registry=r,
        )
        self.latency = Histogram(
            "switchyard_request_duration_seconds",
            "Time from request arrival to the last byte of the response.",
            ["route", "outcome"],
            buckets=_LATENCY_BUCKETS,
            registry=r,
        )
        self.ttft = Histogram(
            "switchyard_time_to_first_token_seconds",
            "Streaming requests: time from arrival to the first chunk sent.",
            ["route"],
            buckets=_LATENCY_BUCKETS,
            registry=r,
        )
        self.overhead = Histogram(
            "switchyard_gateway_overhead_seconds",
            "Time the gateway itself added: total time minus time waiting on providers.",
            buckets=_OVERHEAD_BUCKETS,
            registry=r,
        )
        self.tokens = Counter(
            "switchyard_tokens_total",
            "Tokens billed by providers.",
            ["provider", "model", "direction"],
            registry=r,
        )
        self.cost = Counter(
            "switchyard_cost_usd_total",
            "Estimated provider spend in US dollars.",
            ["provider", "model"],
            registry=r,
        )
        self.upstream_errors = Counter(
            "switchyard_upstream_errors_total",
            "Failed upstream attempts, including ones a retry or fallback recovered.",
            ["provider", "kind"],
            registry=r,
        )
        self.fallbacks = Counter(
            "switchyard_fallbacks_total",
            "Times a request moved on to the next target in its route.",
            ["route"],
            registry=r,
        )
        self.circuit_open = Gauge(
            "switchyard_circuit_open",
            "1 while a provider's circuit breaker is open.",
            ["provider"],
            registry=r,
        )
        self.shadow_picks = Counter(
            "switchyard_shadow_picks_total",
            "Requests a route's shadow policy was asked about, by whether its pick was the plan.",
            ["route", "policy", "agrees"],
            registry=r,
        )
        self.canary_requests = Counter(
            "switchyard_canary_requests_total",
            "Requests on a route with a canary, by arm and how they ended.",
            ["route", "arm", "outcome"],
            registry=r,
        )
        self.canary_active = Gauge(
            "switchyard_canary_active",
            "1 while a route's canary runs, 0 once its guard or an admin has switched it off.",
            ["route"],
            registry=r,
        )
        self.canary_switched_off = Counter(
            "switchyard_canary_switched_off_total",
            "Times a route's canary guard switched it off.",
            ["route"],
            registry=r,
        )
        self.cache_hits = Counter(
            "switchyard_cache_hits_total", "Responses served from the cache.", registry=r
        )
        self.redactions = Counter(
            "switchyard_redactions_total",
            "Identifiers masked before requests left the gateway.",
            registry=r,
        )
        self.inflight = Gauge(
            "switchyard_inflight_requests", "Requests being handled now.", registry=r
        )
        self.ledger_queue = Gauge(
            "switchyard_ledger_queue", "Request records waiting to be written.", registry=r
        )
        self.ledger_dropped = Counter(
            "switchyard_ledger_dropped_total",
            "Request records dropped because the ledger buffer was full.",
            registry=r,
        )
        self.degraded = Gauge(
            "switchyard_degraded",
            "1 while the key store is unreachable and keys are served from cache.",
            registry=r,
        )
        self.replicas = Gauge(
            "switchyard_live_replicas",
            "Live gateway replicas this one shares rate limits with.",
            registry=r,
        )
        self.task_requests = Counter(
            "switchyard_task_requests_total",
            "Requests per task tag (X-Switchyard-Task) and outcome.",
            ["task", "outcome"],
            registry=r,
        )
        self.task_latency = Histogram(
            "switchyard_task_request_duration_seconds",
            "Time from arrival to the last byte, per task tag.",
            ["task"],
            buckets=_LATENCY_BUCKETS,
            registry=r,
        )
        self.task_tokens = Counter(
            "switchyard_task_tokens_total",
            "Tokens billed by providers, per task tag.",
            ["task", "direction"],
            registry=r,
        )
        self.task_cost = Counter(
            "switchyard_task_cost_usd_total",
            "Estimated provider spend in US dollars, per task tag.",
            ["task"],
            registry=r,
        )
        self.samples_kept = Counter(
            "switchyard_samples_kept_total",
            "Requests whose content was kept for evaluation.",
            registry=r,
        )
        self.batches = Counter(
            "switchyard_batches_total",
            "Batches sent to a provider's batch API, and batches whose results were counted.",
            ["provider", "event"],
            registry=r,
        )


class TaskLabels:
    """Gives the first ``limit`` task tags their own metric label and the rest "other"."""

    def __init__(self, limit: int):
        self.limit = limit
        self._seen: set[str] = set()

    def __call__(self, task: str) -> str:
        if task in self._seen:
            return task
        if len(self._seen) < self.limit:
            self._seen.add(task)
            return task
        return "other"


def setup_tracing(app: object, service_name: str = "switchyard-gateway") -> bool:
    """Export traces over OTLP when an endpoint is configured. Returns whether it is on."""
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME", service_name)})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    # No spans per ASGI send/receive: a streamed answer would get one per chunk, which
    # costs real CPU at load and says nothing the request span does not.
    FastAPIInstrumentor.instrument_app(
        app, excluded_urls="healthz,readyz,metrics", exclude_spans=["receive", "send"]
    )
    HTTPXClientInstrumentor().instrument()
    log.info("tracing on, exporting to %s", os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"])
    return True
