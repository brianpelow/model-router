"""The canonical request: what every ingress translates into and every adapter accepts.

Framework sections 3.3 and 5.2. Pure. The engine never sees this object, only the
routing inputs derived from it: the estimated token count and the capabilities the
body's structure needs (P7). Content passes through to the provider untouched.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any

ROLES = {"system", "developer", "user", "assistant", "tool"}
SUPPORTED_FIELDS = {
    "model",
    "messages",
    "max_tokens",
    "max_completion_tokens",
    "temperature",
    "top_p",
    "stop",
    "stream",
    "stream_options",
    "tools",
    "tool_choice",
    "response_format",
    "user",
    "n",
    "seed",
}
# Conservative estimate (ADR 0014, item 1). Common tokenizers average three to four
# UTF-8 bytes per token for English and fewer for code; dividing by three overestimates,
# so holds and the context check err toward refusal. Adopters can supply a tokenizer per
# family through the estimator hook.
BYTES_PER_TOKEN = 3
MESSAGE_OVERHEAD = 4
REQUEST_OVERHEAD = 3
IMAGE_TOKENS = 1_600


class BadRequest(ValueError):
    """The body is malformed or uses something the router does not support. 400."""


@dataclass(frozen=True)
class Message:
    role: str
    content: str | list[dict[str, Any]] | None
    name: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None


@dataclass(frozen=True)
class ChatRequest:
    messages: tuple[Message, ...]
    model: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    stop: tuple[str, ...] = ()
    stream: bool = False
    include_usage: bool = False
    tools: tuple[dict[str, Any], ...] = ()
    tool_choice: Any = None
    response_format: dict[str, Any] | None = None
    user: str | None = None
    seed: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    # W3C trace context. Set by the ingress from the caller's `traceparent` header, then
    # replaced by the router's own before dispatch so providers join the trace (3.4).
    traceparent: str | None = None

    def capabilities(self) -> frozenset[str]:
        """Capabilities the body's structure needs. Structure only, never content."""
        caps = set()
        if self.stream:
            caps.add("streaming")
        if self.tools:
            caps.add("tools")
        if self.response_format and self.response_format.get("type") in (
            "json_object",
            "json_schema",
        ):
            caps.add("json_mode")
        for m in self.messages:
            if isinstance(m.content, list) and any(p.get("type") == "image_url" for p in m.content):
                caps.add("vision")
        return frozenset(caps)


def _number(body: dict, key: str, lo: float, hi: float) -> float | None:
    value = body.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not lo <= value <= hi:
        raise BadRequest(f"{key} must be a number from {lo} to {hi}")
    return float(value)


def _message(raw: Any, index: int) -> Message:
    if not isinstance(raw, dict):
        raise BadRequest(f"messages[{index}] must be an object")
    role = raw.get("role")
    if role not in ROLES:
        raise BadRequest(f"messages[{index}].role must be one of {sorted(ROLES)}")
    content = raw.get("content")
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict) or part.get("type") not in ("text", "image_url"):
                raise BadRequest(f"messages[{index}] has an unsupported content part")
    elif content is not None and not isinstance(content, str):
        raise BadRequest(f"messages[{index}].content must be a string or a list of parts")
    if content is None and not raw.get("tool_calls"):
        raise BadRequest(f"messages[{index}] has no content")
    return Message(
        role=role,
        content=content,
        name=raw.get("name"),
        tool_calls=raw.get("tool_calls"),
        tool_call_id=raw.get("tool_call_id"),
    )


def parse_chat_completions(body: Any) -> ChatRequest:
    """Validate an OpenAI-compatible Chat Completions body. Raises BadRequest."""
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    unknown = sorted(set(body) - SUPPORTED_FIELDS)
    if unknown:
        raise BadRequest(f"unsupported fields: {unknown}")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise BadRequest("messages must be a non-empty list")
    if body.get("n", 1) != 1:
        raise BadRequest("n must be 1")
    max_tokens = body.get("max_completion_tokens", body.get("max_tokens"))
    if max_tokens is not None and (
        isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1
    ):
        raise BadRequest("max_tokens must be a positive integer")
    model = body.get("model")
    if model is not None and not isinstance(model, str):
        raise BadRequest("model must be a string")
    stop = body.get("stop")
    if isinstance(stop, str):
        stop = [stop]
    if stop is not None and (
        not isinstance(stop, list) or len(stop) > 4 or not all(isinstance(s, str) for s in stop)
    ):
        raise BadRequest("stop must be a string or up to four strings")
    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        raise BadRequest("stream must be a boolean")
    tools = body.get("tools") or []
    if not isinstance(tools, list) or not all(
        isinstance(t, dict) and t.get("type") == "function" and "function" in t for t in tools
    ):
        raise BadRequest("tools must be a list of function tools")
    response_format = body.get("response_format")
    if response_format is not None and (
        not isinstance(response_format, dict)
        or response_format.get("type") not in ("text", "json_object", "json_schema")
    ):
        raise BadRequest("response_format.type must be text, json_object or json_schema")
    options = body.get("stream_options") or {}
    if not isinstance(options, dict):
        raise BadRequest("stream_options must be an object")
    return ChatRequest(
        messages=tuple(_message(m, i) for i, m in enumerate(messages)),
        model=model,
        max_tokens=max_tokens,
        temperature=_number(body, "temperature", 0, 2),
        top_p=_number(body, "top_p", 0, 1),
        stop=tuple(stop or ()),
        stream=stream,
        include_usage=bool(options.get("include_usage", False)),
        tools=tuple(tools),
        tool_choice=body.get("tool_choice"),
        response_format=response_format,
        user=body.get("user"),
        seed=body.get("seed"),
    )


def _tokens(text: str) -> int:
    return math.ceil(len(text.encode("utf-8")) / BYTES_PER_TOKEN)


def estimate_input_tokens(request: ChatRequest) -> int:
    """Deterministic, conservative input token estimate (framework step 3, ADR 0014)."""
    total = REQUEST_OVERHEAD
    for m in request.messages:
        total += MESSAGE_OVERHEAD
        if isinstance(m.content, str):
            total += _tokens(m.content)
        elif isinstance(m.content, list):
            for part in m.content:
                if part.get("type") == "text":
                    total += _tokens(str(part.get("text", "")))
                else:
                    total += IMAGE_TOKENS
        if m.tool_calls:
            total += _tokens(json.dumps(m.tool_calls, sort_keys=True))
    if request.tools:
        total += _tokens(json.dumps(list(request.tools), sort_keys=True))
    if request.response_format and request.response_format.get("json_schema"):
        total += _tokens(json.dumps(request.response_format["json_schema"], sort_keys=True))
    return total
