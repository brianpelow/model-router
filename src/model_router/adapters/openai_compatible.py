"""Adapter for any endpoint that speaks the OpenAI Chat Completions API.

Needs the `server` extra (httpx). The API key is read from the deployment's environment
by name when the adapter is built. A caller's credentials are never forwarded
(section 7.1). Tests inject an httpx transport, so no network is used.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from typing import Any

import httpx

from ..canonical import ChatRequest
from ..model import Model
from .base import Completion, Delta, ProviderError, StreamEnd, Usage


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if value is None:
        return None
    try:
        return max(float(value), 0.0)
    except ValueError:
        return None


def _error(response: httpx.Response) -> ProviderError:
    status = response.status_code
    text = response.text[:200]
    if status == 429:
        return ProviderError("throttled", text, _retry_after(response))
    if status in (408, 504):
        return ProviderError("timeout", text)
    if status >= 500:
        return ProviderError("server_error", text, _retry_after(response))
    return ProviderError("client_error", f"{status} {text}")


def _messages(request: ChatRequest) -> list[dict[str, Any]]:
    out = []
    for m in request.messages:
        msg: dict[str, Any] = {"role": m.role, "content": m.content}
        if m.name:
            msg["name"] = m.name
        if m.tool_calls:
            msg["tool_calls"] = m.tool_calls
        if m.tool_call_id:
            msg["tool_call_id"] = m.tool_call_id
        out.append(msg)
    return out


def to_body(model: Model, request: ChatRequest, stream: bool) -> dict[str, Any]:
    """The provider body. The model is always the catalog's provider id, never the hint."""
    body: dict[str, Any] = {"model": model.provider_model_id, "messages": _messages(request)}
    if request.max_tokens is not None:
        body["max_tokens"] = request.max_tokens
    for key in ("temperature", "top_p", "seed", "user", "response_format", "tool_choice"):
        value = getattr(request, key)
        if value is not None:
            body[key] = value
    if request.stop:
        body["stop"] = list(request.stop)
    if request.tools:
        body["tools"] = list(request.tools)
    if stream:
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
    return body


def _trace_headers(request: ChatRequest) -> dict[str, str]:
    """The router's trace context for the provider (section 3.4). Never the caller's
    credentials or any other caller header (section 7.1)."""
    return {"traceparent": request.traceparent} if request.traceparent else {}


def _usage(raw) -> Usage | None:
    if not isinstance(raw, dict) or "completion_tokens" not in raw:
        return None
    try:
        return Usage(int(raw.get("prompt_tokens", 0)), int(raw["completion_tokens"]))
    except (TypeError, ValueError):
        return None


class OpenAICompatibleAdapter:
    def __init__(
        self,
        base_url: str,
        api_key_env: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        key = os.environ.get(api_key_env, "") if api_key_env else ""
        headers = {"authorization": f"Bearer {key}"} if key else {}
        self._client = httpx.Client(base_url=base_url, headers=headers, transport=transport)

    def complete(self, model: Model, request: ChatRequest, timeout_s: float) -> Completion:
        try:
            response = self._client.post(
                "/chat/completions",
                json=to_body(model, request, False),
                headers=_trace_headers(request),
                timeout=timeout_s,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout", str(exc)) from exc
        except httpx.TransportError as exc:
            raise ProviderError("server_error", str(exc)) from exc
        if response.status_code != 200:
            raise _error(response)
        try:
            data = response.json()
            choice = data["choices"][0]
            message = choice["message"]
            return Completion(
                content=message.get("content"),
                finish_reason=choice.get("finish_reason") or "stop",
                usage=_usage(data.get("usage")),
                provider_model=data.get("model"),
                tool_calls=message.get("tool_calls"),
            )
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ProviderError("server_error", "malformed provider response") from exc

    def stream(
        self, model: Model, request: ChatRequest, timeout_s: float
    ) -> Iterator[Delta | StreamEnd]:
        body = to_body(model, request, True)
        try:
            with self._client.stream(
                "POST",
                "/chat/completions",
                json=body,
                headers=_trace_headers(request),
                timeout=timeout_s,
            ) as response:
                if response.status_code != 200:
                    response.read()
                    raise _error(response)
                usage, finish, reported = None, "stop", None
                for line in response.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        yield StreamEnd(finish, usage, reported)
                        return
                    try:
                        chunk = json.loads(payload)
                        reported = chunk.get("model") or reported
                        usage = _usage(chunk.get("usage")) or usage
                        deltas = []
                        for choice in chunk.get("choices") or []:
                            delta = choice.get("delta") or {}
                            if delta.get("content") or delta.get("tool_calls"):
                                deltas.append(Delta(delta.get("content"), delta.get("tool_calls")))
                            if choice.get("finish_reason"):
                                finish = choice["finish_reason"]
                    except (ValueError, AttributeError, TypeError) as exc:
                        raise ProviderError("server_error", "malformed stream chunk") from exc
                    yield from deltas
                raise ProviderError(
                    "server_error", "stream ended without [DONE]", billed=usage or Usage()
                )
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout", str(exc)) from exc
        except httpx.TransportError as exc:
            raise ProviderError("server_error", str(exc)) from exc
