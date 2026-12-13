"""The provider adapter contract (framework section 5.2, P6).

An adapter turns a canonical request into one provider call. It never decides, retries
or falls back: the runtime does that, inside the ranked set (P3). Every failure is a
ProviderError with one of a fixed set of kinds, so retry rules are provider-neutral.
"""

from __future__ import annotations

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
    usage: Usage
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
    usage: Usage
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

    No report is accepted: the call was pinned by id. A dated snapshot of the catalog id
    (`gpt-x` reported as `gpt-x-2026-01-01`) is the same model. A prompt router's report
    must be one of its declared members, matched by id or by the tail of an ARN.
    (ADR 0014, item 8.)
    """
    if reported is None:
        return True
    if model.kind == "prompt_router":
        return any(
            reported == m or reported.endswith("/" + m) or reported.endswith(":" + m)
            for m in model.members
        )
    pid = model.provider_model_id
    return reported == pid or reported.startswith(pid + "-") or reported.endswith("/" + pid)
