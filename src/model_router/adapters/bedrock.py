"""Adapter for the Amazon Bedrock Converse API.

The adapter takes any client with `converse(**kwargs)` and `converse_stream(**kwargs)`,
which a boto3 `bedrock-runtime` client provides (install the `bedrock` extra). Tests
pass a fake client, so no network and no AWS SDK are needed. Errors are classified by
the error code botocore puts on its exceptions, so this module never imports botocore.

Translation limits, recorded in ADR 0014 item 7: images must be data URLs, because
Bedrock does not fetch URLs; `response_format` is not translated, so a JSON request to a
Bedrock model fails as a client error rather than returning unvalidated text.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from typing import Any

from ..canonical import ChatRequest
from ..model import Model
from .base import Completion, Delta, ProviderError, StreamEnd, Usage

# Compared lowercased: botocore names in-stream errors in lowerCamel case, for example
# `throttlingException` (ADR 0015, item 7).
THROTTLED = {"throttlingexception", "toomanyrequestsexception", "servicequotaexceededexception"}
TIMEOUT = {"modeltimeoutexception", "requesttimeout", "requesttimeoutexception"}
SERVER = {
    "internalserverexception",
    "serviceunavailableexception",
    "modelnotreadyexception",
    "modelstreamerrorexception",
}
STOP_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "content_filtered": "content_filter",
    "guardrail_intervened": "content_filter",
}
IMAGE_FORMATS = {"image/png": "png", "image/jpeg": "jpeg", "image/gif": "gif", "image/webp": "webp"}


def classify(exc: Exception) -> ProviderError:
    """Map a botocore or transport exception to a provider-neutral error kind."""
    code = None
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = (response.get("Error") or {}).get("Code")
    name = type(exc).__name__
    key = (code or "").lower()
    if key in THROTTLED:
        return ProviderError("throttled", code)
    if key in TIMEOUT or "Timeout" in name:
        return ProviderError("timeout", code or name)
    if key in SERVER or name in ("EndpointConnectionError", "ConnectionClosedError"):
        return ProviderError("server_error", code or name)
    return ProviderError("client_error", code or name)


def bedrock_client(region: str, read_timeout_s: float = 60.0, connect_timeout_s: float = 5.0):
    """A bedrock-runtime client suited to the router: bounded timeouts and no SDK retries,
    because the router does its own retries inside the request deadline. Needs boto3."""
    import boto3
    from botocore.config import Config

    config = Config(
        read_timeout=read_timeout_s,
        connect_timeout=connect_timeout_s,
        retries={"max_attempts": 1, "mode": "standard"},
    )
    return boto3.client("bedrock-runtime", region_name=region, config=config)


def _image(url: str) -> dict:
    if not url.startswith("data:") or ";base64," not in url:
        raise ProviderError("client_error", "Bedrock images must be base64 data URLs")
    header, data = url[5:].split(";base64,", 1)
    fmt = IMAGE_FORMATS.get(header)
    if fmt is None:
        raise ProviderError("client_error", f"unsupported image type {header}")
    try:
        raw = base64.b64decode(data, validate=True)
    except ValueError as exc:
        raise ProviderError("client_error", "image data is not valid base64") from exc
    return {"image": {"format": fmt, "source": {"bytes": raw}}}


def _blocks(content) -> list[dict]:
    if content is None:
        return []
    if isinstance(content, str):
        return [{"text": content}] if content else []
    out = []
    for part in content:
        if part.get("type") == "text":
            out.append({"text": part.get("text", "")})
        else:
            out.append(_image((part.get("image_url") or {}).get("url", "")))
    return out


def to_converse(model: Model, request: ChatRequest) -> dict[str, Any]:
    """The Converse request. Any shape it cannot translate is a client error."""
    try:
        return _to_converse(model, request)
    except ProviderError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ProviderError("client_error", f"cannot translate request: {exc}") from exc


def _to_converse(model: Model, request: ChatRequest) -> dict[str, Any]:
    """Consecutive turns with the same role are merged, because Converse requires roles to
    alternate, and tool results travel in a user turn."""
    if request.response_format and request.response_format.get("type") != "text":
        raise ProviderError("client_error", "response_format is not translated for Bedrock")
    system, messages = [], []
    for m in request.messages:
        if m.role in ("system", "developer"):
            system.extend(_blocks(m.content))
            continue
        if m.role == "tool":
            role = "user"
            text = m.content if isinstance(m.content, str) else json.dumps(m.content)
            blocks = [{"toolResult": {"toolUseId": m.tool_call_id, "content": [{"text": text}]}}]
        else:
            role = m.role
            blocks = _blocks(m.content)
            for call in m.tool_calls or []:
                fn = call.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError as exc:
                    raise ProviderError("client_error", "tool call arguments are not JSON") from exc
                blocks.append(
                    {
                        "toolUse": {
                            "toolUseId": call.get("id"),
                            "name": fn.get("name"),
                            "input": args,
                        }
                    }
                )
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})
    kwargs: dict[str, Any] = {"modelId": model.provider_model_id, "messages": messages}
    if system:
        kwargs["system"] = system
    config: dict[str, Any] = {}
    if request.max_tokens is not None:
        config["maxTokens"] = request.max_tokens
    if request.temperature is not None:
        config["temperature"] = request.temperature
    if request.top_p is not None:
        config["topP"] = request.top_p
    if request.stop:
        config["stopSequences"] = list(request.stop)
    if config:
        kwargs["inferenceConfig"] = config
    if request.tools:
        kwargs["toolConfig"] = {
            "tools": [
                {
                    "toolSpec": {
                        "name": t["function"]["name"],
                        "description": t["function"].get("description", ""),
                        "inputSchema": {"json": t["function"].get("parameters", {})},
                    }
                }
                for t in request.tools
            ]
        }
    return kwargs


def _reported(trace: dict | None) -> str | None:
    return ((trace or {}).get("promptRouter") or {}).get("invokedModelId")


def _usage(raw) -> Usage | None:
    if not isinstance(raw, dict) or "outputTokens" not in raw:
        return None
    try:
        return Usage(int(raw.get("inputTokens", 0)), int(raw["outputTokens"]))
    except (TypeError, ValueError):
        return None


class BedrockConverseAdapter:
    def __init__(self, client: Any):
        self._client = client

    def complete(self, model: Model, request: ChatRequest, timeout_s: float) -> Completion:
        kwargs = to_converse(model, request)
        try:
            response = self._client.converse(**kwargs)
        except ProviderError:
            raise
        except Exception as exc:
            raise classify(exc) from exc
        try:
            return self._parse(response)
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise ProviderError("server_error", "malformed Converse response") from exc

    @staticmethod
    def _parse(response: dict) -> Completion:
        blocks = ((response.get("output") or {}).get("message") or {}).get("content") or []
        text = "".join(b["text"] for b in blocks if "text" in b)
        calls = [
            {
                "id": b["toolUse"].get("toolUseId"),
                "type": "function",
                "function": {
                    "name": b["toolUse"].get("name"),
                    "arguments": json.dumps(b["toolUse"].get("input", {})),
                },
            }
            for b in blocks
            if "toolUse" in b
        ]
        return Completion(
            content=text or None,
            finish_reason=STOP_REASONS.get(response.get("stopReason"), "stop"),
            usage=_usage(response.get("usage")),
            provider_model=_reported(response.get("trace")),
            tool_calls=calls or None,
        )

    def stream(
        self, model: Model, request: ChatRequest, timeout_s: float
    ) -> Iterator[Delta | StreamEnd]:
        kwargs = to_converse(model, request)
        try:
            response = self._client.converse_stream(**kwargs)
        except Exception as exc:
            raise classify(exc) from exc
        finish, usage, reported = "stop", None, None
        tools: dict[int, dict] = {}
        try:
            for event in response.get("stream", []):
                if "contentBlockStart" in event:
                    start = event["contentBlockStart"]
                    tool = (start.get("start") or {}).get("toolUse")
                    if tool:
                        index = start.get("contentBlockIndex", 0)
                        tools[index] = {"id": tool.get("toolUseId"), "name": tool.get("name")}
                        yield Delta(
                            tool_calls=[
                                {
                                    "index": index,
                                    "id": tool.get("toolUseId"),
                                    "type": "function",
                                    "function": {"name": tool.get("name"), "arguments": ""},
                                }
                            ]
                        )
                elif "contentBlockDelta" in event:
                    block = event["contentBlockDelta"]
                    delta = block.get("delta") or {}
                    if "text" in delta:
                        yield Delta(content=delta["text"])
                    elif "toolUse" in delta:
                        index = block.get("contentBlockIndex", 0)
                        yield Delta(
                            tool_calls=[
                                {
                                    "index": index,
                                    "function": {"arguments": delta["toolUse"].get("input", "")},
                                }
                            ]
                        )
                elif "messageStop" in event:
                    finish = STOP_REASONS.get(event["messageStop"].get("stopReason"), "stop")
                elif "metadata" in event:
                    usage = _usage(event["metadata"].get("usage"))
                    reported = _reported(event["metadata"].get("trace")) or reported
        except ProviderError:
            raise
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise ProviderError("server_error", "malformed Converse stream event") from exc
        except Exception as exc:
            raise classify(exc) from exc
        yield StreamEnd(finish, usage, reported)
