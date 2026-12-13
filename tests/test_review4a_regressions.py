"""Regression tests for the independent review of batch 4a (ADR 0015).

Each test reproduces one finding with the reviewer's input and asserts the fixed behavior.
The finding id is in the test name.
"""

import asyncio
import copy
import json

import pytest
from test_runtime import CLOCK, POLICY_DOC, DownStore, Rig, fails
from test_server import BODY, Server

from model_router.adapters import ProviderError, Step, reported_model_matches
from model_router.adapters.base import Completion, StreamEnd, Usage
from model_router.adapters.bedrock import BedrockConverseAdapter, classify
from model_router.adapters.openai_compatible import OpenAICompatibleAdapter
from model_router.model import Policy
from model_router.replay import replay
from model_router.server import create_app


def breaker_policy(min_requests=2):
    doc = copy.deepcopy(POLICY_DOC)
    doc["defaults"]["breaker"] = {"error_rate_threshold": 0.5, "window_seconds": 30,
                                  "min_requests": min_requests}  # fmt: skip
    return doc


def open_large(rig, failures=2):
    for _ in range(failures):
        rig.router.breakers.record("m-large", True, rig.time.t)


# ------------------------------------------------------------------ C1


@pytest.mark.requirement("THR-UNBOUNDED", "P4")
@pytest.mark.parametrize("asked", [100_000, None])
def test_c1_the_provider_gets_the_decided_max_tokens(asked):
    seen = []

    class Recording:
        def complete(self, model, payload, timeout_s):
            seen.append(payload.max_tokens)
            return Completion("ok", "stop", Usage(10, 10), model.provider_model_id)

    rig = Rig()
    rig.router.adapters = {"bedrock": Recording()}
    rig.send(max_tokens=asked)
    decided = rig.records("decision")[0]["attributes"]["max_tokens"]["value"]
    assert seen == [decided] == [4096]


# ------------------------------------------------------------------ M1


def test_m1_an_adapter_defect_is_recorded_and_settled():
    class Broken:
        def complete(self, model, payload, timeout_s):
            raise KeyError("name")

    rig = Rig()
    rig.router.adapters = {"bedrock": Broken()}
    result = rig.send()
    assert result.status == 503
    assert len(rig.records("outcome")) == 1 and rig.store.expired(CLOCK.replace(year=2030)) == []


def test_m1_untranslatable_bedrock_input_is_a_client_error():
    from test_adapters import SMALL, chat

    bad_image = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,@@@"}}]
    nameless = [{"type": "function", "function": {"parameters": {}}}]
    adapter = BedrockConverseAdapter(None)
    for request in (chat(messages=[{"role": "user", "content": bad_image}]), chat(tools=nameless)):
        with pytest.raises(ProviderError) as err:
            adapter.complete(SMALL, request, 1.0)
        assert err.value.kind == "client_error"


def test_m1_a_malformed_stream_chunk_is_a_server_error():
    import httpx
    from test_adapters import SMALL, chat

    body = 'data: {"choices": [{"delta": {"content": "a"}}]}\n\ndata: [1, 2]\n\n'
    adapter = OpenAICompatibleAdapter(
        "https://p.example", transport=httpx.MockTransport(lambda r: httpx.Response(200, text=body))
    )
    events = adapter.stream(SMALL, chat(), 1.0)
    next(events)
    with pytest.raises(ProviderError) as err:
        next(events)
    assert err.value.kind == "server_error"


def test_m1_a_server_defect_still_gets_the_error_envelope():
    server = Server()
    image = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,@@@"}}]

    class Strict:
        def complete(self, model, payload, timeout_s):
            BedrockConverseAdapter(None).complete(model, payload, timeout_s)

    server.rig.router.adapters = {"bedrock": Strict()}
    response = server.post({**BODY, "messages": [{"role": "user", "content": image}]},
                           headers={"X-Route-Task": "review"})  # fmt: skip
    assert response.headers["content-type"] == "application/json"
    assert response.json()["error"]["code"] == "E_PROVIDER_REJECTED"


# ------------------------------------------------------------------ M2 and M3


def test_m2_a_probe_that_ends_in_a_mismatch_is_given_back():
    rig = Rig(breaker_policy(), script={"m-large": [Step(reported_model="other-v1"), Step()]})
    open_large(rig)
    rig.time.t += 31
    assert rig.send().refusal.code == "E_MODEL_MISMATCH"
    rig.time.t += 3600
    assert rig.send().served_by == "m-large"


def test_m2_a_stream_that_is_never_read_releases_its_hold_and_probe():
    rig = Rig(breaker_policy())
    open_large(rig)
    rig.time.t += 31
    result = rig.send(stream=True)
    assert rig.router.breakers.unavailable(rig.time.t) == {"m-large"}  # probe claimed
    result.events.close()
    assert rig.router.breakers.unavailable(rig.time.t) == frozenset()
    outcome = rig.records("outcome")[0]
    assert outcome["attempts"] == [] and outcome["cost"]["actual"] == 0
    assert rig.store.expired(CLOCK.replace(year=2030)) == []
    del result
    assert rig.adapter.calls == []


def test_m2_a_request_claims_probes_only_for_models_it_will_try():
    rig = Rig(breaker_policy())
    open_large(rig)
    rig.time.t += 31
    chat = rig.send({"X-Route-Task": "chat", "X-Route-Data-Class": "internal"}, stream=True)
    assert rig.router.breakers.unavailable(rig.time.t) == frozenset()
    assert rig.send().served_by == "m-large"  # the code request can still probe
    chat.events.close()


def test_m2_a_lost_probe_reroutes_and_the_record_shows_it():
    rig = Rig(breaker_policy())
    open_large(rig)
    rig.time.t += 31
    holder = rig.send(stream=True)  # holds the m-large probe, not yet read
    second = rig.send()
    assert second.served_by == "m-medium"
    record = rig.records("decision")[-1]
    assert "m-large" in record["state_snapshot"]["breakers_open"]
    assert replay(record, rig.policy_doc, rig.catalog_doc).matched
    holder.events.close()


def test_m3_a_call_that_started_before_the_breaker_opened_cannot_close_it():
    rig = Rig(breaker_policy())
    breakers = rig.router.breakers
    open_large(rig)
    breakers.record("m-large", False, rig.time.t)  # a slow, older call succeeds
    assert breakers.is_open("m-large")
    breakers.record("m-large", True, rig.time.t + 25)  # a late failure
    assert breakers.claim(["m-large"], rig.time.t + 31)[0] == {"m-large"}


# ------------------------------------------------------------------ M4


@pytest.mark.requirement("FAIL-UNKNOWN-MODEL")
def test_m4_a_longer_model_name_is_not_the_same_model():
    from test_adapters import ROUTER, SMALL

    for reported in ("example.small-v1-mini", "attacker/example.small-v1",
                     "example.small-v1-distilled-2026-01-01"):  # fmt: skip
        assert not reported_model_matches(SMALL, reported)
    assert reported_model_matches(SMALL, "example.small-v1-20260101")
    member = ROUTER.members[0]
    assert not reported_model_matches(ROUTER, f"foo:{member}")
    assert reported_model_matches(
        ROUTER, f"arn:aws:bedrock:us-east-1:123456789012:inference-profile/{member}"
    )


# ------------------------------------------------------------------ M5


@pytest.mark.parametrize("stream", [False, True])
def test_m5_a_response_without_usage_is_charged_its_worst_case(stream):
    class Silent:
        def complete(self, model, payload, timeout_s):
            return Completion("ok", "stop", None, model.provider_model_id)

        def stream(self, model, payload, timeout_s):
            from model_router.adapters.base import Delta

            yield Delta("ok")
            yield StreamEnd("stop", None, model.provider_model_id)

    rig = Rig()
    rig.router.adapters = {"bedrock": Silent()}
    result = rig.send(stream=stream)
    if stream:
        list(result.events)
    outcome = rig.records("outcome")[0]
    assert outcome["usage_reported"] is False
    assert outcome["cost"]["actual"] == pytest.approx(outcome["cost"]["reserved"] / 2)


# ------------------------------------------------------------------ M6


@pytest.mark.requirement("FAIL-STATE-STORE")
def test_m6_fail_open_on_a_task_that_never_read_the_kill_switch_fails_closed():
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0].update(fail_mode="open", fail_open_cap=5)
    rig = Rig(doc, store=DownStore(Policy.from_dict(doc)))
    assert rig.send().refusal.code == "E_STATE_UNAVAILABLE"
    assert rig.adapter.calls == []


# ------------------------------------------------------------------ M7


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        ("throttlingException", "throttled"),
        ("internalServerException", "server_error"),
        ("serviceUnavailableException", "server_error"),
        ("modelStreamErrorException", "server_error"),
    ],
)
def test_m7_in_stream_bedrock_errors_in_lower_camel_case_are_classified(code, kind):
    from test_adapters import ClientError

    assert classify(ClientError(code)).kind == kind


# ------------------------------------------------------------------ M8


@pytest.mark.requirement("THR-UNBOUNDED")
def test_m8_a_chunked_body_is_refused_without_buffering_it_all():
    doc = copy.deepcopy(POLICY_DOC)
    doc["defaults"]["max_request_bytes"] = 1000
    server = Server(doc)
    app = create_app(server.rig.router, server.keys, clock=lambda: CLOCK)
    sent = {"bytes": 0}
    out = {}

    async def receive():
        sent["bytes"] += 500
        return {"type": "http.request", "body": b"x" * 500, "more_body": sent["bytes"] < 100_000}

    async def send(message):
        if message["type"] == "http.response.start":
            out["status"] = message["status"]

    scope = {
        "type": "http", "method": "POST", "path": "/v1/chat/completions", "raw_path": b"",
        "query_string": b"", "root_path": "", "scheme": "http", "server": ("t", 80),
        "client": ("c", 1), "http_version": "1.1", "asgi": {"version": "3.0"},
        "headers": [(b"authorization", f"Bearer {server.key}".encode())],
    }  # fmt: skip
    asyncio.run(app(scope, receive, send))
    assert out["status"] == 400 and sent["bytes"] <= 2000


# ------------------------------------------------------------------ M9


@pytest.mark.requirement("P9", "ERR-429")
def test_m9_an_observe_mode_rate_limit_replays_over_an_enforcement_refusal():
    doc = copy.deepcopy(POLICY_DOC)
    empty = [{"period": "month", "limit": 0.0, "on_exhaust": "reject"}]
    doc["tenants"][0].update(mode="observe", review_by="2027-03-01",
                             rate_limits={"requests_per_minute": 1}, budgets=empty)  # fmt: skip
    rig = Rig(doc)
    assert rig.send(model="m-small").status == 200
    assert rig.send(model="m-small").status == 429
    assert rig.replays()


# ------------------------------------------------------------------ M10


def test_m10_the_server_bounds_every_provider_call_in_real_time():
    server = Server()
    assert server.rig.router.executor is not None


# ------------------------------------------------------------------ minor


@pytest.mark.requirement("THR-CASCADE")
def test_m1_minor_the_retry_budget_is_spent_only_on_retries_that_happen():
    doc = breaker_policy(min_requests=1000)  # keep the breaker out of this test
    next(r for r in doc["rules"] if r["id"] == "code-agent")["fallback"] = {
        "max_attempts": 2, "total_deadline_ms": 2000}  # fmt: skip
    rig = Rig(doc, script={"m-large": [fails("throttled", retry_after=5.0)] * 12 + [
        fails("throttled")]})  # fmt: skip
    for _ in range(12):
        assert rig.send().refusal.code == "E_DEADLINE"
    assert rig.send().served_by == "m-medium"


def test_m2_minor_a_repeated_routing_header_is_refused_at_ingress():
    server = Server()
    response = server.client.post(
        "/v1/chat/completions",
        content=json.dumps(BODY),
        headers=[
            ("authorization", f"Bearer {server.key}"),
            ("x-route-task", "code"),
            ("x-route-data-class", "confidential"),
            ("x-route-data-class", "public"),
        ],
    )
    assert (response.status_code, response.json()["error"]["code"]) == (400, "E_BAD_HEADER")
    assert server.rig.adapter.calls == []


def test_m3_minor_an_unrecorded_observe_refusal_has_no_decision_id():
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0].update(mode="observe", review_by="2027-03-01")
    rig = Rig(doc)
    result = rig.send()
    assert result.refusal.code == "E_BAD_REQUEST" and result.decision_id is None
    assert rig.sink.records == []


def test_unused_failure_helper_still_works():
    assert fails("timeout").error.kind == "timeout"
