"""The Chat Completions ingress, end to end through FastAPI's test client. No network:
the providers are the scripted adapter."""

import copy
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from test_runtime import CATALOG_DOC, CLOCK, POLICY_DOC, Rig, fails

from model_router.adapters import Step
from model_router.keys import PREFIX, KeyLimitError, KeyStore
from model_router.server import create_app

BODY = {"model": "m-large", "messages": [{"role": "user", "content": "Hello"}], "max_tokens": 50}
CODE = {"X-Route-Task": "code", "X-Route-Data-Class": "internal"}


class Server:
    def __init__(self, policy_doc=None, catalog_doc=None, script=None, store=None):
        self.rig = Rig(policy_doc, catalog_doc, script, store)
        self.keys = KeyStore()
        self.key = self.keys.issue("tenant", "t-app", CLOCK)
        self.client = TestClient(create_app(self.rig.router, self.keys, clock=lambda: CLOCK))

    def post(self, body=None, headers=None, key="default", **kwargs):
        h = {"Authorization": f"Bearer {self.key if key == 'default' else key}", **CODE}
        h.update(headers or {})
        return self.client.post("/v1/chat/completions", json=body or BODY, headers=h, **kwargs)


# ------------------------------------------------------------------ authentication


def test_keys_are_prefixed_hashed_expiring_and_limited_to_two():
    keys = KeyStore()
    first = keys.issue("tenant", "t-app", CLOCK)
    assert first.startswith(PREFIX)
    assert first not in repr(keys._keys)  # only the hash is stored
    keys.issue("tenant", "t-app", CLOCK)
    with pytest.raises(KeyLimitError):
        keys.issue("tenant", "t-app", CLOCK)
    assert keys.resolve(first, "tenant", CLOCK) == "t-app"
    assert keys.resolve(first, "tenant", CLOCK + timedelta(days=91)) is None
    assert keys.resolve(first, "attester", CLOCK) is None
    with pytest.raises(ValueError):
        keys.issue("tenant", "t-other", CLOCK, lifetime=timedelta(days=365))


@pytest.mark.requirement("ERR-BODY")
def test_a_missing_or_bad_key_is_401_with_the_standard_envelope():
    server = Server()
    for key in ("", "mr_not-a-key"):
        response = server.post(key=key)
        assert response.status_code == 401
        error = response.json()["error"]
        assert (error["type"], error["code"]) == ("authentication_error", "E_UNAUTHENTICATED")
    assert server.rig.adapter.calls == [] and server.rig.sink.records == []


def test_attested_attributes_need_an_attester_credential():
    doc = copy.deepcopy(POLICY_DOC)
    server = Server(doc)
    attester = server.keys.issue("attester", "classifier-svc", CLOCK)
    headers = {"X-Route-Attr-complexity": "high"}
    assert server.post(headers=headers).json()["error"]["code"] == "E_ENTITLEMENT"
    ok = server.post(headers={**headers, "X-Attester-Key": attester})
    assert ok.status_code == 200
    record = server.rig.records("decision")[-1]
    assert record["attributes"]["complexity"]["attester"] == "classifier-svc"
    assert server.post(headers={**headers, "X-Attester-Key": server.key}).status_code == 401


# ------------------------------------------------------------------ success


@pytest.mark.requirement("ERR-BODY", "P6")
def test_a_routed_completion_looks_like_chat_completions_with_route_headers():
    server = Server()
    response = server.post()
    assert response.status_code == 200
    body = response.json()
    decision_id = response.headers["X-Route-Decision-Id"]
    assert body["decision_id"] == decision_id and body["id"] == f"chatcmpl-{decision_id}"
    assert response.headers["X-Route-Model"] == body["model"] == "m-large"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "ok"}
    assert body["usage"]["completion_tokens"] == 25
    assert server.rig.replays()


def test_the_model_hint_is_reported_and_the_response_model_is_authoritative():
    server = Server()
    response = server.post({**BODY, "model": "not-in-catalog"})
    assert response.headers["X-Route-Model"] == "m-large"
    assert server.rig.records("decision")[0]["hint"] == "ignored_unknown"


# ------------------------------------------------------------------ refusals


@pytest.mark.requirement("ERR-BODY")
def test_refusals_carry_decision_id_rule_eliminations_and_provenance():
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0]["budgets"] = [{"period": "month", "limit": 0.0, "on_exhaust": "reject"}]
    response = Server(doc).post(headers={"X-Route-Data-Class": "confidential"}, body={
        **BODY, "max_tokens": None})  # fmt: skip
    assert response.status_code == 402
    error = response.json()["error"]
    assert error["code"] == "E_BUDGET" and error["type"] == "budget_exhausted"
    assert error["decision_id"] == response.headers["X-Route-Decision-Id"]
    assert error["rule_id"] == "code-agent"
    assert {e["code"] for e in error["eliminated"]} == {"E_BUDGET"}
    assert error["attributes"]["max_tokens"]["provenance"] == "defaulted"
    assert "Retry-After" not in response.headers


@pytest.mark.requirement("THR-BOUNDARY-PROBE")
def test_refusals_name_only_models_the_tenant_could_ever_use():
    doc = copy.deepcopy(POLICY_DOC)
    rule = next(r for r in doc["rules"] if r["id"] == "chat-fast")
    rule["candidates"] = [c for c in rule["candidates"] if c != "m-medium"]
    headers = {"X-Route-Task": "chat", "X-Route-Data-Class": "confidential"}
    response = Server(doc).post(headers=headers)
    assert response.status_code == 422
    error = response.json()["error"]
    named = {e["model"] for e in error["eliminated"]}
    # m-eu sits outside the tenant's residency, so its existence is not disclosed.
    assert "m-eu" not in named
    assert named  # models the tenant could use are still explained


@pytest.mark.requirement("ERR-429")
def test_rate_limited_responses_carry_retry_after():
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0]["rate_limits"] = {"requests_per_minute": 1}
    server = Server(doc)
    assert server.post().status_code == 200
    response = server.post()
    assert response.status_code == 429 and int(response.headers["Retry-After"]) >= 1
    assert response.json()["error"]["type"] == "rate_limit_error"


@pytest.mark.requirement("FAIL-ALL-DOWN")
def test_all_providers_down_is_503_with_retry_after():
    server = Server(script={"m-large": [fails("server_error")], "m-medium": [fails("timeout")]})
    response = server.post()
    assert response.status_code == 503 and "Retry-After" in response.headers
    assert response.json()["error"]["code"] == "E_ALL_UNAVAILABLE"


@pytest.mark.requirement("ERR-504")
def test_deadline_is_504_without_retry_after():
    doc = copy.deepcopy(POLICY_DOC)
    rule = next(r for r in doc["rules"] if r["id"] == "code-agent")
    rule["fallback"] = {"max_attempts": 2, "total_deadline_ms": 500}
    response = Server(doc, script={"m-large": [Step(delay_s=1.0)]}).post()
    assert response.status_code == 504 and "Retry-After" not in response.headers


@pytest.mark.requirement("THR-UNBOUNDED")
def test_bodies_over_the_size_limit_and_unsupported_fields_are_400():
    doc = copy.deepcopy(POLICY_DOC)
    doc["defaults"]["max_request_bytes"] = 200
    server = Server(doc)
    big = {**BODY, "messages": [{"role": "user", "content": "x" * 500}]}
    response = server.post(big)
    assert (response.status_code, response.json()["error"]["code"]) == (400, "E_BAD_REQUEST")
    assert server.post({**BODY, "logprobs": True}).status_code == 400
    raw = server.client.post("/v1/chat/completions", content=b"{not json",
                             headers={"Authorization": f"Bearer {server.key}"})  # fmt: skip
    assert raw.status_code == 400
    assert server.rig.adapter.calls == []


def test_an_unsupported_contract_version_is_refused():
    response = Server().post(headers={"X-Route-Version": "2"})
    assert (response.status_code, response.json()["error"]["code"]) == (400, "E_BAD_HEADER")


def test_dry_run_explains_without_dispatching_or_recording():
    server = Server()
    response = server.post(headers={"X-Route-Dry-Run": "true"})
    body = response.json()
    assert body["dry_run"] is True and body["ranked"] == ["m-large", "m-medium"]
    assert server.rig.adapter.calls == [] and server.rig.sink.records == []


# ------------------------------------------------------------------ streaming


def events(response):
    lines = [line[6:] for line in response.text.split("\n") if line.startswith("data: ")]
    return [line if line == "[DONE]" else json.loads(line) for line in lines]


def test_a_stream_is_server_sent_events_ending_in_done_with_usage():
    server = Server()
    response = server.post({**BODY, "stream": True, "stream_options": {"include_usage": True}})
    assert response.status_code == 200
    assert response.headers["X-Route-Model"] == "m-large"
    chunks = events(response)
    assert chunks[-1] == "[DONE]"
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks[:-1]
                   if c.get("choices"))  # fmt: skip
    assert text == "ok-0 ok-1 ok-2 "
    assert chunks[-2]["usage"]["completion_tokens"] == 25
    assert server.rig.records("outcome")[0]["streamed"] is True


@pytest.mark.requirement("FAIL-MIDSTREAM")
def test_a_mid_stream_drop_ends_with_an_error_event_and_no_done():
    server = Server(script={"m-large": [Step(chunks=4, drop_after=1)]})
    chunks = events(server.post({**BODY, "stream": True}))
    assert "[DONE]" not in chunks
    assert chunks[-1]["error"]["code"] == "E_STREAM_INTERRUPTED"
    assert server.rig.adapter.calls == ["m-large"]


def test_a_stream_that_never_starts_is_a_plain_error_response():
    server = Server(
        script={"m-large": [fails("server_error")], "m-medium": [fails("server_error")]}
    )
    response = server.post({**BODY, "stream": True})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "E_ALL_UNAVAILABLE"


def test_health():
    assert Server().client.get("/healthz").json() == {"status": "ok"}


def test_catalog_doc_is_untouched():
    assert CATALOG_DOC["models"][0]["id"] == "m-small"
