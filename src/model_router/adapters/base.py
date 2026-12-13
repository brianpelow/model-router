"""The provider adapter contract (framework section 5.2, P6).

An adapter turns a canonical request into one provider call. It never decides, retries
or falls back: the runtime does that, inside the ranked set (P3). Every failure is a
ProviderError with one of a fixed set of kinds, so retry rules are provider-neutral.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..canonical import ChatRequest
from ..model import Model

KINDS = ("timeout", "throttled", "server_error", "client_error")


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class Completion:
    content: str | None
    finish_reason: str
    # None when the provider did not report usage. The runtime then charges the attempt's
    # worst case, so spend is never left uncharged (ADR 0015, item 5).
    usage: Usage | None
    provider_model: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


@dataclass(frozen=True)
class Delta:
    """One streamed piece of the response."""

    content: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


@dataclass(frozen=True)
class StreamEnd:
    finish_reason: str
    usage: Usage | None
    provider_model: str | None = None


@dataclass
class ProviderError(Exception):
    kind: str
    message: str = ""
    retry_after_s: float | None = None
    # Tokens the provider billed for the failed call, when it says so.
    billed: Usage = field(default_factory=Usage)

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"unknown provider error kind {self.kind!r}")
        super().__init__(f"{self.kind}: {self.message}")


class Adapter(Protocol):
    """One per provider value in the catalog. Credentials come from the deployment,
    never from the caller (section 7.1)."""

    def complete(self, model: Model, request: ChatRequest, timeout_s: float) -> Completion: ...

    def stream(
        self, model: Model, request: ChatRequest, timeout_s: float
    ) -> Iterator[Delta | StreamEnd]: ...


def reported_model_matches(model: Model, reported: str | None) -> bool:
    """Is the model the provider says served the call one the catalog entry covers?

    No report is accepted: the call was pinned by id. Otherwise the report must be the id
    itself or a dated snapshot of it (`gpt-x-2026-01-01` or `gpt-x-20260101`), never a
    longer name that merely starts with it. A prompt router's report must name one of its
    declared members, by id or as a Bedrock foundation-model or inference-profile ARN.
    (ADR 0014 item 8, ADR 0015 item 4.)
    """
    if reported is None:
        return True
    if model.kind == "prompt_router":
        return any(_same(reported, m) or _arn_of(reported, m) for m in model.members)
    return _same(reported, model.provider_model_id)


DATED = r"(?:-\d{4}-\d{2}-\d{2}|-\d{8})?"


def _same(reported: str, model_id: str) -> bool:
    return re.fullmatch(re.escape(model_id) + DATED, reported) is not None


def _arn_of(reported: str, model_id: str) -> bool:
    pattern = (
        r"arn:aws[a-z-]*:bedrock:[a-z0-9-]*:\d*:(?:foundation-model|inference-profile)/"
        + re.escape(model_id)
        + DATED
    )
    return re.fullmatch(pattern, reported) is not None
