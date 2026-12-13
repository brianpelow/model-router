"""Traces and metrics in the OpenTelemetry GenAI conventions (framework sections 3.4, 5.2, 6.1).

Pure: this module builds OTLP/JSON and parses trace context, and performs no I/O.
Exporters live in `telemetry_export.py`.

The GenAI conventions are at Development status, so every attribute name the router
emits is defined in this module and nowhere else (section 5.2). When the conventions
change, this is the only file that moves. A test enforces that no other module spells a
`gen_ai.` name.

Telemetry is derived from what the router already decided and recorded. It never feeds
back into a decision, and a failure to export never fails a request (ADR 0018).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

# ------------------------------------------------------------------ attribute names
# OpenTelemetry GenAI semantic conventions, inference client spans (Development status).
GEN_AI_OPERATION_NAME = "gen_ai.operation.name"
GEN_AI_PROVIDER_NAME = "gen_ai.provider.name"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_REQUEST_MAX_TOKENS = "gen_ai.request.max_tokens"
GEN_AI_RESPONSE_MODEL = "gen_ai.response.model"
GEN_AI_RESPONSE_ID = "gen_ai.response.id"
GEN_AI_USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
GEN_AI_TOKEN_TYPE = "gen_ai.token.type"
ERROR_TYPE = "error.type"
OPERATION_CHAT = "chat"

# Metric instruments from the same conventions.
METRIC_TOKEN_USAGE = "gen_ai.client.token.usage"
METRIC_OPERATION_DURATION = "gen_ai.client.operation.duration"
# The router's own SLI (section 6.1): request received to first dispatch.
METRIC_ADDED_LATENCY = "model_router.added_latency"

# Provider names the conventions define, keyed by catalog provider.
PROVIDER_NAMES = {"bedrock": "aws.bedrock", "openai_compatible": "openai", "fake": "fake"}

# The router's own attributes, in its own namespace.
ROUTER_DECISION_ID = "model_router.decision_id"
ROUTER_TENANT = "model_router.tenant"
ROUTER_RULE = "model_router.rule_id"
ROUTER_MODE = "model_router.mode"
ROUTER_CATALOG_MODEL = "model_router.catalog_model"
ROUTER_ATTEMPT = "model_router.attempt"
ROUTER_OUTCOME = "model_router.outcome"
ROUTER_REFUSAL_CODE = "model_router.refusal_code"
ROUTER_STATUS = "model_router.status"
ROUTER_SERVED_BY = "model_router.served_by"
ROUTER_COST = "model_router.cost"
ROUTER_ADDED_LATENCY_MS = "model_router.added_latency_ms"
ROUTER_POLICY_SHA = "model_router.policy_sha256"
ROUTER_WOULD_REFUSE = "model_router.observe.would_refuse"

SERVICE_NAME = "service.name"
SCOPE_NAME = "model_router"
ROUTE_SPAN_NAME = "model_router.route"

# OTLP span kinds.
KIND_INTERNAL, KIND_SERVER, KIND_CLIENT = 1, 2, 3
STATUS_OK, STATUS_ERROR = 1, 2

# ------------------------------------------------------------------ trace context

_HEX = frozenset("0123456789abcdef")
_ZERO_TRACE, _ZERO_SPAN = "0" * 32, "0" * 16


@dataclass(frozen=True)
class TraceContext:
    """The router's place in a trace. `parent_span_id` is the caller's span, if it sent one."""

    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    flags: str = "01"

    def outgoing(self) -> str:
        """The `traceparent` sent to providers: the caller's trace, the router's span."""
        return f"00-{self.trace_id}-{self.span_id}-{self.flags}"


def parse_traceparent(value: str | None) -> tuple[str, str, str] | None:
    """(trace_id, parent_span_id, flags) from a W3C `traceparent`, or None if it is not
    one the router can join. An invalid header starts a new trace, as W3C Trace Context
    requires, and is never a reason to refuse a request."""
    if not value:
        return None
    parts = value.strip().split("-")
    if len(parts) < 4:
        return None
    version, trace_id, parent, flags = parts[:4]
    lengths = (len(version), len(trace_id), len(parent), len(flags)) == (2, 32, 16, 2)
    if not lengths or not all(set(p) <= _HEX for p in parts[:4]):
        return None
    if version == "ff" or trace_id == _ZERO_TRACE or parent == _ZERO_SPAN:
        return None
    # Version 00 has exactly four fields. Later versions may add fields after them.
    if version == "00" and len(parts) != 4:
        return None
    return trace_id, parent, flags


def context_for(traceparent: str | None, new_ids: tuple[str, str]) -> TraceContext:
    """Join the caller's trace if it sent a valid one, otherwise start a new trace."""
    new_trace, new_span = new_ids
    parsed = parse_traceparent(traceparent)
    if parsed is None:
        return TraceContext(new_trace, new_span)
    trace_id, parent, flags = parsed
    return TraceContext(trace_id, new_span, parent, flags)


# ------------------------------------------------------------------ OTLP/JSON

ATTEMPT_ERRORS = {
    "timeout": "timeout",
    "throttled": "throttled",
    "server_error": "server_error",
    "client_error": "client_error",
    "stream_dropped": "stream_dropped",
    "model_mismatch": "model_mismatch",
    "unknown": "unknown",
}


@dataclass
class RequestTelemetry:
    """What one request contributes to telemetry, gathered as the pipeline runs."""

    context: TraceContext
    started_at: datetime
    decision: dict
    outcome: dict | None = None
    providers: dict[str, tuple[str, str]] = field(default_factory=dict)
    # Seconds from request receipt to each attempt's start, and to the end of the request.
    attempt_offsets_s: list[float] = field(default_factory=list)
    # Whether the provider reported each attempt's usage. Unreported usage was charged at
    # the worst case, which is a cost figure, not token usage, so it is not exported.
    attempt_usage_reported: list[bool] = field(default_factory=list)
    duration_s: float = 0.0
    added_latency_s: float | None = None


def _nanos(dt: datetime, offset_s: float = 0.0) -> str:
    return str(int(dt.timestamp() * 1_000_000_000) + int(offset_s * 1_000_000_000))


def _value(v) -> dict:
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    return {"stringValue": str(v)}


def _attrs(d: dict) -> list[dict]:
    return [{"key": k, "value": _value(v)} for k, v in d.items() if v is not None]


def _span_id(base: str, index: int) -> str:
    """A child span id derived from the router span id, so spans are reproducible from a
    record and never collide within a request."""
    n = (int(base, 16) + index + 1) % (1 << 64) or 1
    return f"{n:016x}"


def request_result(
    decision: dict, outcome: dict | None
) -> tuple[int | None, str | None, str | None]:
    """(status, code, would-refuse code) as the caller saw it.

    An observe-mode request that enforcement would have refused was still sent where the
    caller named (P9), so its result is the outcome's, and the refusal it would have met is
    reported separately. Treating it as a refusal would count served requests as failures.
    """
    o = outcome or {}
    refusal = decision.get("refusal")
    result = o.get("result")
    would = None
    if decision.get("mode") == "observe" and decision.get("observe_dispatch"):
        would = (refusal or {}).get("code")
        refusal = None
    if refusal:
        return refusal.get("status"), refusal.get("code"), would
    if result:
        return result.get("status"), result.get("code"), would
    if o.get("served_by"):
        return 200, None, would
    return None, None, would


def route_span(t: RequestTelemetry) -> dict:
    d, o = t.decision, t.outcome or {}
    status_code, code, would = request_result(d, t.outcome)
    attrs = {
        ROUTER_DECISION_ID: d.get("decision_id"),
        ROUTER_TENANT: d.get("tenant"),
        ROUTER_RULE: d.get("rule_id"),
        ROUTER_MODE: d.get("mode"),
        ROUTER_POLICY_SHA: d.get("policy_sha256"),
        ROUTER_STATUS: status_code,
        ROUTER_REFUSAL_CODE: code,
        ROUTER_WOULD_REFUSE: would,
        ROUTER_SERVED_BY: o.get("served_by"),
        ROUTER_COST: (o.get("cost") or {}).get("actual"),
        ROUTER_ADDED_LATENCY_MS: (
            round(t.added_latency_s * 1000, 3) if t.added_latency_s is not None else None
        ),
    }
    span = {
        "traceId": t.context.trace_id,
        "spanId": t.context.span_id,
        "name": ROUTE_SPAN_NAME,
        "kind": KIND_SERVER,
        "startTimeUnixNano": _nanos(t.started_at),
        "endTimeUnixNano": _nanos(t.started_at, t.duration_s),
        "attributes": _attrs(attrs),
        "status": {"code": STATUS_ERROR if code else STATUS_OK},
    }
    if t.context.parent_span_id:
        span["parentSpanId"] = t.context.parent_span_id
    return span


def attempt_spans(t: RequestTelemetry) -> list[dict]:
    """One CLIENT inference span per attempt, named `chat {provider model}`."""
    spans = []
    attempts = (t.outcome or {}).get("attempts", [])
    max_tokens = (t.decision.get("attributes", {}).get("max_tokens") or {}).get("value")
    for i, a in enumerate(attempts):
        provider, provider_model = t.providers.get(a["model"], ("unknown", a["model"]))
        offset = t.attempt_offsets_s[i] if i < len(t.attempt_offsets_s) else 0.0
        reported = _reported(t, i)
        ok = a["outcome"] == "ok"
        served = ok and (t.outcome or {}).get("served_by") == a["model"]
        attrs = {
            GEN_AI_OPERATION_NAME: OPERATION_CHAT,
            GEN_AI_PROVIDER_NAME: PROVIDER_NAMES.get(provider, provider),
            GEN_AI_REQUEST_MODEL: provider_model,
            GEN_AI_REQUEST_MAX_TOKENS: max_tokens,
            GEN_AI_RESPONSE_MODEL: (
                (t.outcome or {}).get("provider_reported_model") if served else None
            ),
            GEN_AI_USAGE_INPUT_TOKENS: a["usage"]["input_tokens"] if reported else None,
            GEN_AI_USAGE_OUTPUT_TOKENS: a["usage"]["output_tokens"] if reported else None,
            ERROR_TYPE: None if ok else ATTEMPT_ERRORS.get(a["outcome"], "other"),
            ROUTER_CATALOG_MODEL: a["model"],
            ROUTER_ATTEMPT: i + 1,
            ROUTER_OUTCOME: a["outcome"],
            ROUTER_COST: a["cost"],
        }
        spans.append(
            {
                "traceId": t.context.trace_id,
                "spanId": _span_id(t.context.span_id, i),
                "parentSpanId": t.context.span_id,
                "name": f"{OPERATION_CHAT} {provider_model}",
                "kind": KIND_CLIENT,
                "startTimeUnixNano": _nanos(t.started_at, offset),
                "endTimeUnixNano": _nanos(t.started_at, offset + a["latency_ms"] / 1000),
                "attributes": _attrs(attrs),
                "status": {"code": STATUS_OK if ok else STATUS_ERROR},
            }
        )
    return spans


def spans_for(t: RequestTelemetry) -> list[dict]:
    """The route span and one client span per attempt, for one request."""
    return [route_span(t), *attempt_spans(t)]


def wrap_spans(spans: list[dict], service: str = "model-router") -> dict:
    """An OTLP/JSON `ExportTraceServiceRequest` holding the given spans."""
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": _attrs({SERVICE_NAME: service})},
                "scopeSpans": [{"scope": {"name": SCOPE_NAME}, "spans": spans}],
            }
        ]
    }


def resource_spans(items: list[RequestTelemetry], service: str = "model-router") -> dict:
    """An OTLP/JSON `ExportTraceServiceRequest` for a batch of requests."""
    return wrap_spans([s for t in items for s in spans_for(t)], service)


def _reported(t: RequestTelemetry, i: int) -> bool:
    flags = t.attempt_usage_reported
    return flags[i] if i < len(flags) else True


def metric_points(t: RequestTelemetry) -> list[tuple[str, float, dict]]:
    """(instrument, value, attributes) for the GenAI client metrics and the router's SLI.

    A failed attempt's duration carries `error.type`, which the conventions require when
    the operation failed. Token usage is a point only when the provider reported it."""
    points = []
    for i, a in enumerate((t.outcome or {}).get("attempts", [])):
        provider, provider_model = t.providers.get(a["model"], ("unknown", a["model"]))
        base = {
            GEN_AI_OPERATION_NAME: OPERATION_CHAT,
            GEN_AI_PROVIDER_NAME: PROVIDER_NAMES.get(provider, provider),
            GEN_AI_REQUEST_MODEL: provider_model,
        }
        duration = dict(base)
        if a["outcome"] != "ok":
            duration[ERROR_TYPE] = ATTEMPT_ERRORS.get(a["outcome"], "other")
        points.append((METRIC_OPERATION_DURATION, a["latency_ms"] / 1000, duration))
        if not _reported(t, i):
            continue
        for kind, key in (("input", "input_tokens"), ("output", "output_tokens")):
            points.append((METRIC_TOKEN_USAGE, a["usage"][key], {**base, GEN_AI_TOKEN_TYPE: kind}))
    if t.added_latency_s is not None:
        points.append(
            (METRIC_ADDED_LATENCY, t.added_latency_s, {ROUTER_TENANT: t.decision.get("tenant")})
        )
    return points


# Histogram bounds. Token counts and seconds follow the GenAI conventions' advice; the
# router's added latency uses millisecond-scale bounds around its 25 ms objective.
TOKEN_BOUNDS = [1, 4, 16, 64, 256, 1024, 4096, 16384, 65536, 262144, 1048576]
DURATION_BOUNDS = [0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.28, 2.56, 5.12, 10.24, 20.48]
ADDED_BOUNDS = [0.001, 0.0025, 0.005, 0.01, 0.015, 0.02, 0.025, 0.05, 0.1, 0.25]
UNITS = {METRIC_TOKEN_USAGE: "{token}", METRIC_OPERATION_DURATION: "s", METRIC_ADDED_LATENCY: "s"}
BOUNDS = {
    METRIC_TOKEN_USAGE: TOKEN_BOUNDS,
    METRIC_OPERATION_DURATION: DURATION_BOUNDS,
    METRIC_ADDED_LATENCY: ADDED_BOUNDS,
}


def metrics_payload(
    points: list[tuple[str, float, dict]],
    start_ns: int,
    end_ns: int,
    service: str = "model-router",
) -> dict:
    """An OTLP/JSON `ExportMetricsServiceRequest`: one delta histogram per instrument, one
    data point per distinct attribute set."""
    grouped: dict[str, dict[tuple, list[float]]] = {}
    for name, value, attrs in points:
        key = tuple(sorted((k, v) for k, v in attrs.items() if v is not None))
        grouped.setdefault(name, {}).setdefault(key, []).append(value)
    metrics = []
    for name in sorted(grouped):
        bounds = BOUNDS[name]
        data_points = []
        for key, values in sorted(grouped[name].items(), key=lambda kv: repr(kv[0])):
            counts = [0] * (len(bounds) + 1)
            for v in values:
                counts[next((i for i, b in enumerate(bounds) if v <= b), len(bounds))] += 1
            data_points.append(
                {
                    "attributes": _attrs(dict(key)),
                    "startTimeUnixNano": str(start_ns),
                    "timeUnixNano": str(end_ns),
                    "count": str(len(values)),
                    "sum": float(sum(values)),
                    "bucketCounts": [str(c) for c in counts],
                    "explicitBounds": [float(b) for b in bounds],
                    "min": float(min(values)),
                    "max": float(max(values)),
                }
            )
        metrics.append(
            {
                "name": name,
                "unit": UNITS[name],
                "histogram": {"aggregationTemporality": 1, "dataPoints": data_points},
            }
        )
    return {
        "resourceMetrics": [
            {
                "resource": {"attributes": _attrs({SERVICE_NAME: service})},
                "scopeMetrics": [{"scope": {"name": SCOPE_NAME}, "metrics": metrics}],
            }
        ]
    }
