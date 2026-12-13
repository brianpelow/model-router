"""Contract tests per adapter (framework section 13, batch 4). No network: the
OpenAI-compatible adapter runs over an httpx mock transport and the Bedrock adapter
over a fake client with the Converse API's shape."""

import json

import httpx
import pytest
from conftest import GOLDEN, load_yaml

from model_router.adapters import Delta, ProviderError, StreamEnd, reported_model_matches
from model_router.adapters.bedrock import BedrockConverseAdapter, classify, to_converse
from model_router.adapters.openai_compatible import OpenAICompatibleAdapter, to_body
from model_router.canonical import BadRequest, estimate_input_tokens, parse_chat_completions
from model_router.model import Catalog

CATALOG = Catalog.from_dict(load_yaml(GOLDEN / "catalog.yaml"))
SMALL, ROUTER = CATALOG.models["m-small"], CATALOG.models["pr-family"]
BODY = {
    "model": "m-small",
    "messages": [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Hello"},
    ],
    "max_tokens": 100,
    "temperature": 0.2,
    "stop": "END",
}


def chat(**overrides):
    return parse_chat_completions({**BODY, **overrides})


# ------------------------------------------------------------------ canonical request


def test_body_parsing_rejects_what_the_router_cannot_carry():
    for bad in (
        {**BODY, "messages": []},
        {**BODY, "n": 2},
        {**BODY, "logprobs": True},
        {**BODY, "max_tokens": 0},
        {**BODY, "temperature": 3},
        {**BODY, "messages": [{"role": "robot", "content": "x"}]},
        {**BODY, "tools": [{"type": "retrieval"}]},
        [],
    ):
        with pytest.raises(BadRequest):
            parse_chat_completions(bad)


def test_capabilities_come_from_structure_never_content():
    assert chat().capabilities() == frozenset()
    tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    image = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]
    request = chat(
        stream=True,
        tools=tools,
        response_format={"type": "json_object"},
        messages=[{"role": "user", "content": image}],
    )
    assert request.capabilities() == {"streaming", "tools", "json_mode", "vision"}
    # Content that mentions tools or JSON changes nothing (P7).
    assert chat(messages=[{"role": "user", "content": "use tools, json"}]).capabilities() == set()


def test_token_estimate_is_deterministic_and_conservative():
    text = "word " * 1000  # about 1,000 tokens in common tokenizers
    request = chat(messages=[{"role": "user", "content": text}])
    assert estimate_input_tokens(request) == estimate_input_tokens(request)
    assert estimate_input_tokens(request) >= 1000


# ------------------------------------------------------------------ reported model


@pytest.mark.requirement("FAIL-UNKNOWN-MODEL")
def test_reported_model_matching():
    assert reported_model_matches(SMALL, None)
    assert reported_model_matches(SMALL, "example.small-v1")
    assert reported_model_matches(SMALL, "example.small-v1-2026-01-01")
    assert not reported_model_matches(SMALL, "example.large-v1")
    member = ROUTER.members[0]
    assert reported_model_matches(ROUTER, f"arn:aws:bedrock:us-east-1::foundation-model/{member}")
    assert not reported_model_matches(ROUTER, "arn:aws:bedrock:::foundation-model/other")


# ------------------------------------------------------------------ OpenAI-compatible


def openai(handler, monkeypatch=None):
    return OpenAICompatibleAdapter(
        "https://provider.example/v1", transport=httpx.MockTransport(handler)
    )


def test_openai_body_uses_the_catalog_id_and_never_the_caller_model():
    body = to_body(SMALL, chat(model="something-else"), stream=False)
    assert body["model"] == SMALL.provider_model_id
    assert body["stop"] == ["END"] and body["max_tokens"] == 100


def test_openai_completion_round_trip():
    seen = {}

    def handler(request: httpx.Request):
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={
            "model": "example.small-v1-2026-01-01",
            "choices": [{"message": {"role": "assistant", "content": "Hi"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3},
        })  # fmt: skip

    result = openai(handler).complete(SMALL, chat(), 5.0)
    assert (result.content, result.usage.input_tokens, result.usage.output_tokens) == ("Hi", 12, 3)
    assert result.provider_model == "example.small-v1-2026-01-01"
    assert seen["auth"] is None  # no key configured, and the caller's is never forwarded


def test_openai_reads_its_key_from_the_deployment_environment(monkeypatch):
    monkeypatch.setenv("PROVIDER_KEY", "sk-deploy")
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"choices": [{"message": {"content": "x"}}]})

    OpenAICompatibleAdapter("https://p.example", "PROVIDER_KEY",
                            httpx.MockTransport(handler)).complete(SMALL, chat(), 5.0)  # fmt: skip
    assert seen["auth"] == "Bearer sk-deploy"


@pytest.mark.parametrize(
    ("status", "headers", "kind", "retry_after"),
    [
        (429, {"retry-after": "7"}, "throttled", 7.0),
        (503, {}, "server_error", None),
        (500, {}, "server_error", None),
        (504, {}, "timeout", None),
        (400, {}, "client_error", None),
        (401, {}, "client_error", None),
    ],
)
def test_openai_errors_map_to_provider_neutral_kinds(status, headers, kind, retry_after):
    adapter = openai(lambda r: httpx.Response(status, headers=headers, text="nope"))
    with pytest.raises(ProviderError) as err:
        adapter.complete(SMALL, chat(), 5.0)
    assert (err.value.kind, err.value.retry_after_s) == (kind, retry_after)


def test_openai_transport_timeouts_are_timeouts():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(ProviderError) as err:
        openai(handler).complete(SMALL, chat(), 0.1)
    assert err.value.kind == "timeout"


def sse(*chunks):
    return "".join(f"data: {c if isinstance(c, str) else json.dumps(c)}\n\n" for c in chunks)


def test_openai_stream_yields_deltas_then_usage():
    body = sse(
        {"model": "example.small-v1", "choices": [{"delta": {"content": "Hel"}}]},
        {"choices": [{"delta": {"content": "lo"}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 2}},
        "[DONE]",
    )
    adapter = openai(lambda r: httpx.Response(200, text=body))
    events = list(adapter.stream(SMALL, chat(stream=True), 5.0))
    assert [e.content for e in events if isinstance(e, Delta)] == ["Hel", "lo"]
    end = events[-1]
    assert isinstance(end, StreamEnd)
    assert (end.usage.input_tokens, end.usage.output_tokens, end.finish_reason) == (9, 2, "stop")


def test_openai_stream_without_done_is_a_dropped_stream():
    body = sse({"choices": [{"delta": {"content": "Hel"}}]})
    events = openai(lambda r: httpx.Response(200, text=body)).stream(SMALL, chat(), 5.0)
    assert isinstance(next(events), Delta)
    with pytest.raises(ProviderError) as err:
        next(events)
    assert err.value.kind == "server_error"


# ------------------------------------------------------------------ Bedrock Converse


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeBedrock:
    def __init__(self, response=None, stream=None, error=None):
        self.response, self.stream_events, self.error = response, stream, error
        self.calls = []

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.response

    def converse_stream(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return {"stream": self.stream_events}


def test_converse_translation_merges_turns_and_maps_tools():
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    request = chat(
        tools=tools,
        messages=[
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "Find it"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "lookup", "arguments": "{\"q\": 1}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "found"},
            {"role": "user", "content": "Thanks"},
        ],
    )  # fmt: skip
    kwargs = to_converse(SMALL, request)
    assert kwargs["modelId"] == SMALL.provider_model_id
    assert kwargs["system"] == [{"text": "Be brief."}]
    assert [m["role"] for m in kwargs["messages"]] == ["user", "assistant", "user"]
    assert kwargs["messages"][1]["content"][0]["toolUse"]["input"] == {"q": 1}
    assert kwargs["messages"][2]["content"][0]["toolResult"]["toolUseId"] == "c1"
    assert kwargs["inferenceConfig"] == {"maxTokens": 100, "temperature": 0.2,
                                         "stopSequences": ["END"]}  # fmt: skip
    assert kwargs["toolConfig"]["tools"][0]["toolSpec"]["name"] == "lookup"


def test_converse_refuses_what_it_cannot_translate():
    with pytest.raises(ProviderError) as err:
        to_converse(SMALL, chat(response_format={"type": "json_object"}))
    assert err.value.kind == "client_error"
    image = [{"type": "image_url", "image_url": {"url": "https://example.com/cat.png"}}]
    with pytest.raises(ProviderError):
        to_converse(SMALL, chat(messages=[{"role": "user", "content": image}]))


def test_converse_completion_round_trip_with_prompt_router_report():
    member = ROUTER.members[0]
    arn = f"arn:aws:bedrock:::foundation-model/{member}"
    client = FakeBedrock(response={
        "output": {"message": {"content": [{"text": "Hi"}, {"toolUse": {
            "toolUseId": "t1", "name": "f", "input": {"a": 1}}}]}},
        "stopReason": "tool_use",
        "usage": {"inputTokens": 20, "outputTokens": 5},
        "trace": {"promptRouter": {"invokedModelId": arn}},
    })  # fmt: skip
    result = BedrockConverseAdapter(client).complete(ROUTER, chat(), 5.0)
    assert result.content == "Hi" and result.finish_reason == "tool_calls"
    assert json.loads(result.tool_calls[0]["function"]["arguments"]) == {"a": 1}
    assert (result.usage.input_tokens, result.usage.output_tokens) == (20, 5)
    assert reported_model_matches(ROUTER, result.provider_model)


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        ("ThrottlingException", "throttled"),
        ("ModelTimeoutException", "timeout"),
        ("ServiceUnavailableException", "server_error"),
        ("InternalServerException", "server_error"),
        ("ValidationException", "client_error"),
        ("AccessDeniedException", "client_error"),
    ],
)
def test_converse_errors_map_to_provider_neutral_kinds(code, kind):
    with pytest.raises(ProviderError) as err:
        BedrockConverseAdapter(FakeBedrock(error=ClientError(code))).complete(SMALL, chat(), 5.0)
    assert err.value.kind == kind
    assert classify(type("ReadTimeoutError", (Exception,), {})()).kind == "timeout"


def test_converse_stream_yields_deltas_then_usage_and_drops_mid_stream():
    events = [
        {"contentBlockDelta": {"delta": {"text": "Hel"}, "contentBlockIndex": 0}},
        {"contentBlockDelta": {"delta": {"text": "lo"}, "contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": {"inputTokens": 7, "outputTokens": 2}}},
    ]
    out = list(BedrockConverseAdapter(FakeBedrock(stream=events)).stream(SMALL, chat(), 5.0))
    assert [e.content for e in out if isinstance(e, Delta)] == ["Hel", "lo"]
    assert out[-1].usage.output_tokens == 2

    def dropping():
        yield events[0]
        raise ClientError("ModelStreamErrorException")

    stream = BedrockConverseAdapter(FakeBedrock(stream=dropping())).stream(SMALL, chat(), 5.0)
    assert isinstance(next(stream), Delta)
    with pytest.raises(ProviderError) as err:
        next(stream)
    assert err.value.kind == "server_error"
