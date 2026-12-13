"""Telemetry: OpenTelemetry GenAI conventions, trace context and the off-path export.

Framework sections 3.4, 5.2 and 6.1, ADR 0018. No network: exporters send to memory.
"""

import ast
import json
import threading

import pytest
from test_runtime import CODE, ROOT, Rig, fails
from test_server import Server

from model_router import telemetry as tm
from model_router.adapters import Step
from model_router.telemetry import (
    RequestTelemetry,
    TraceContext,
    context_for,
    metric_points,
    metrics_payload,
    parse_traceparent,
    resource_spans,
)
from model_router.telemetry_export import FileSender, TelemetryExporter

CALLER = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


def collecting_rig(**kw):
    rig = Rig(**kw)
    got: list[RequestTelemetry] = []
    rig.router.telemetry = got.append
    return rig, got


def span_attrs(span) -> dict:
    return {a["key"]: next(iter(a["value"].values())) for a in span["attributes"]}


# ------------------------------------------------------------------ trace context


@pytest.mark.requirement("OBS-TRACE-CONTEXT")
@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "garbage",
        "00-" + "0" * 32 + "-00f067aa0ba902b7-01",  # all-zero trace id
        "00-4bf92f3577b34da6a3ce929d0e0e4736-" + "0" * 16 + "-01",  # all-zero parent
        "ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",  # forbidden version
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01-extra",
        "00-4BF92F3577B34DA6A3CE929D0E0E473-00f067aa0ba902b7-01",  # 31 hex digits
    ],
)
def test_an_invalid_traceparent_starts_a_new_trace(value):
    assert parse_traceparent(value) is None
    ctx = context_for(value, ("a" * 32, "b" * 16))
    assert (ctx.trace_id, ctx.span_id, ctx.parent_span_id) == ("a" * 32, "b" * 16, None)


@pytest.mark.requirement("OBS-TRACE-CONTEXT")
def test_a_valid_traceparent_is_joined_and_the_router_span_goes_out():
    ctx = context_for(CALLER, ("a" * 32, "b" * 16))
    assert ctx.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert ctx.parent_span_id == "00f067aa0ba902b7"
    assert ctx.outgoing() == "00-4bf92f3577b34da6a3ce929d0e0e4736-" + "b" * 16 + "-01"


@pytest.mark.requirement("OBS-TRACE-CONTEXT")
def test_the_record_carries_the_callers_trace_and_providers_receive_the_routers_span():
    server = Server()
    response = server.post(headers={"traceparent": CALLER})
    assert response.status_code == 200
    record = server.rig.records("decision")[-1]
    assert record["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    sent = server.rig.adapter.traceparents[-1]
    assert sent == f"00-{record['trace_id']}-{record['span_id']}-01"
    # The caller's own span id is never forwarded as the provider's parent.
    assert "00f067aa0ba902b7" not in sent


@pytest.mark.requirement("OBS-TRACE-CONTEXT")
def test_without_a_traceparent_the_router_starts_a_trace_and_still_propagates_it():
    server = Server()
    assert server.post().status_code == 200
    record = server.rig.records("decision")[-1]
    assert server.rig.adapter.traceparents[-1] == f"00-{record['trace_id']}-{record['span_id']}-01"


@pytest.mark.requirement("OBS-TRACE-CONTEXT")
def test_the_openai_compatible_adapter_sends_traceparent_and_no_caller_credentials():
    httpx = pytest.importorskip("httpx")
    from test_runtime import CATALOG_DOC

    from model_router.adapters.openai_compatible import OpenAICompatibleAdapter
    from model_router.canonical import parse_chat_completions
    from model_router.model import Catalog

    seen = []

    def handler(request):
        seen.append(dict(request.headers))
        body = {
            "model": "x",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        return httpx.Response(200, json=body)

    adapter = OpenAICompatibleAdapter("http://provider", transport=httpx.MockTransport(handler))
    model = next(iter(Catalog.from_dict(CATALOG_DOC).models.values()))
    payload = parse_chat_completions({"messages": [{"role": "user", "content": "hi"}]})
    from dataclasses import replace

    adapter.complete(model, replace(payload, traceparent=CALLER), 5)
    assert seen[-1]["traceparent"] == CALLER
    assert "authorization" not in seen[-1]  # no key configured, and never the caller's


# ------------------------------------------------------------------ GenAI conventions


@pytest.mark.requirement("OBS-GENAI-CONVENTIONS")
def test_each_attempt_is_a_genai_client_span_under_the_route_span():
    rig, got = collecting_rig(script={"m-large": [fails("throttled")]})
    rig.send()
    (t,) = got
    payload = resource_spans([t])
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    route, *attempts = spans
    assert route["name"] == tm.ROUTE_SPAN_NAME and route["kind"] == tm.KIND_SERVER
    assert len(attempts) == len(t.outcome["attempts"]) == 2
    for span, attempt in zip(attempts, t.outcome["attempts"], strict=True):
        a = span_attrs(span)
        assert span["kind"] == tm.KIND_CLIENT and span["parentSpanId"] == route["spanId"]
        assert span["name"] == f"chat {a[tm.GEN_AI_REQUEST_MODEL]}"
        assert a[tm.GEN_AI_OPERATION_NAME] == "chat"
        assert a[tm.GEN_AI_PROVIDER_NAME] in tm.PROVIDER_NAMES.values()
        assert int(a[tm.GEN_AI_USAGE_INPUT_TOKENS]) == attempt["usage"]["input_tokens"]
        assert int(a[tm.GEN_AI_USAGE_OUTPUT_TOKENS]) == attempt["usage"]["output_tokens"]
    failed, served = (span_attrs(s) for s in attempts)
    assert failed[tm.ERROR_TYPE] == "throttled" and tm.GEN_AI_RESPONSE_MODEL not in failed
    assert tm.ERROR_TYPE not in served and served[tm.GEN_AI_RESPONSE_MODEL]
    assert len({s["spanId"] for s in spans}) == len(spans)


@pytest.mark.requirement("OBS-GENAI-CONVENTIONS")
def test_metrics_use_the_genai_instruments_with_their_units():
    rig, got = collecting_rig()
    rig.send()
    points = metric_points(got[0])
    names = {p[0] for p in points}
    assert names == {
        tm.METRIC_TOKEN_USAGE,
        tm.METRIC_OPERATION_DURATION,
        tm.METRIC_ADDED_LATENCY,
    }
    token_types = {p[2][tm.GEN_AI_TOKEN_TYPE] for p in points if p[0] == tm.METRIC_TOKEN_USAGE}
    assert token_types == {"input", "output"}
    payload = metrics_payload(points, 0, 1)
    metrics = payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    for metric in metrics:
        assert metric["unit"] == tm.UNITS[metric["name"]]
        for point in metric["histogram"]["dataPoints"]:
            assert sum(int(c) for c in point["bucketCounts"]) == int(point["count"])
            assert len(point["bucketCounts"]) == len(point["explicitBounds"]) + 1


@pytest.mark.requirement("OBS-GENAI-CONVENTIONS")
def test_no_module_but_telemetry_spells_a_genai_attribute_name():
    """Section 5.2: the conventions are at Development status, so their names live in one
    module. A literal `gen_ai.` string anywhere else in the source fails this test."""
    src = ROOT / "src" / "model_router"
    offenders = []
    for path in src.rglob("*.py"):
        if path.name == "telemetry.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and "gen_ai." in node.value
            ):
                offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == []


@pytest.mark.requirement("OBS-GENAI-CONVENTIONS", "P1")
def test_the_telemetry_module_performs_no_io():
    from test_import_contract import SRC, violations

    assert violations(SRC / "telemetry.py") == []


# ------------------------------------------------------------------ off the request path


@pytest.mark.requirement("OBS-OFF-PATH")
def test_a_failing_telemetry_hook_never_fails_or_changes_a_request():
    plain = Rig()
    broken = Rig()

    def explode(_):
        raise RuntimeError("collector down")

    broken.router.telemetry = explode
    a, b = plain.send(), broken.send()
    assert (a.status, a.served_by) == (b.status, b.served_by) == (200, "m-large")
    assert [r["record_sha256"] for r in plain.sink.records] == [
        r["record_sha256"] for r in broken.sink.records
    ]


@pytest.mark.requirement("OBS-OFF-PATH")
def test_a_full_queue_drops_telemetry_instead_of_waiting():
    sent = []
    exporter = TelemetryExporter(lambda path, payload: sent.append(path), max_queue=2)
    rig, got = collecting_rig()
    rig.send()
    for _ in range(5):
        exporter(got[0])
    assert exporter.dropped == 3
    assert exporter.flush() == 2 and sent


@pytest.mark.requirement("OBS-OFF-PATH")
def test_an_export_failure_is_counted_not_raised():
    def down(path, payload):
        raise OSError("connection refused")

    errors = []
    exporter = TelemetryExporter(down, on_error=errors.append)
    rig, got = collecting_rig()
    rig.send()
    exporter(got[0])
    exporter.flush()
    assert exporter.failed == 2 and len(errors) == 2


@pytest.mark.requirement("OBS-OFF-PATH")
def test_refusals_are_traced_with_their_code():
    rig, got = collecting_rig()
    rig.send(headers={"X-Route-Task": "code", "X-Route-Data-Class": "secret"})
    (t,) = got
    route = resource_spans([t])["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    assert span_attrs(route)[tm.ROUTER_REFUSAL_CODE] == t.decision["refusal"]["code"]
    assert route["status"]["code"] == tm.STATUS_ERROR


@pytest.mark.requirement("OBS-OFF-PATH")
def test_the_exporter_writes_otlp_json_lines_and_flushes_on_shutdown(tmp_path):
    exporter = TelemetryExporter(FileSender(tmp_path), interval_s=60).start()
    rig, got = collecting_rig()
    rig.send()
    exporter(got[0])
    exporter.shutdown()
    traces = [json.loads(line) for line in (tmp_path / "traces.jsonl").read_text().splitlines()]
    assert traces and traces[0]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert (tmp_path / "metrics.jsonl").is_file()


# ------------------------------------------------------------------ added latency


@pytest.mark.requirement("SLO-ADDED-LATENCY")
def test_added_latency_runs_from_receipt_to_first_dispatch():
    """Section 6.1: measured from the request received to the first dispatch. The fake
    timer moves only when the test moves it, so the measurement is exact."""
    rig, got = collecting_rig(script={"m-large": [Step(delay_s=3.0)]})
    received = rig.time.timer()
    rig.time.sleep(0.004)  # authentication and parsing, before the router sees the request
    from model_router.canonical import estimate_input_tokens, parse_chat_completions
    from model_router.model import Request

    payload = parse_chat_completions({"messages": [{"role": "user", "content": "x"}]})
    request = Request("t-app", dict(CODE), estimate_input_tokens(payload), None, None, None,
                      payload.capabilities())  # fmt: skip
    assert rig.router.handle(request, payload, received).status == 200
    (t,) = got
    # The provider's own three seconds are not router-added latency.
    assert t.added_latency_s == pytest.approx(0.004)
    assert t.duration_s == pytest.approx(3.004)


@pytest.mark.requirement("SLO-ADDED-LATENCY")
def test_a_refusal_has_no_added_latency_because_nothing_was_dispatched():
    rig, got = collecting_rig()
    rig.send(headers={"X-Route-Task": "code", "X-Route-Data-Class": "secret"})
    assert got[0].added_latency_s is None


def test_telemetry_is_thread_safe_under_concurrent_requests():
    rig, got = collecting_rig()
    threads = [threading.Thread(target=rig.send) for _ in range(20)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(got) == 20
    assert len({t.decision["decision_id"] for t in got}) == 20


def test_trace_context_is_frozen():
    ctx = TraceContext("a" * 32, "b" * 16)
    with pytest.raises(AttributeError):
        ctx.trace_id = "c"  # type: ignore[misc]
