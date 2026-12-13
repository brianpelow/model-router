"""A scripted provider for tests, demos and fault injection. No network."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from ..canonical import ChatRequest, estimate_input_tokens
from ..model import Model
from .base import Completion, Delta, ProviderError, StreamEnd, Usage


@dataclass
class Step:
    """What one call to a model does.

    `error` fails the call. `delay_s` passes through the injected sleep before answering,
    which is how a test makes a call outlive its timeout. `drop_after` ends a stream with
    an error after that many chunks. `reported_model` overrides what the provider says
    served the call.
    """

    error: ProviderError | None = None
    text: str = "ok"
    output_tokens: int = 25
    delay_s: float = 0.0
    chunks: int = 3
    drop_after: int | None = None
    reported_model: str | None = None
    tool_calls: list | None = None


@dataclass
class ScriptedAdapter:
    """Plays a script per catalog id. The last step of a script repeats."""

    script: dict[str, list[Step]] = field(default_factory=dict)
    sleep: Callable[[float], None] = lambda s: None
    calls: list[str] = field(default_factory=list)
    # The trace context each call carried, so tests can see propagation (section 3.4).
    traceparents: list[str | None] = field(default_factory=list)
    # Keep `calls` and `traceparents`. Tests do; a long-running gateway does not, because
    # the lists would grow with every request (ADR 0019).
    record: bool = True

    def __post_init__(self):
        self._lock = threading.Lock()
        self._position: dict[str, int] = {}

    def _next(self, model: Model) -> Step:
        with self._lock:
            if self.record:
                self.calls.append(model.id)
            steps = self.script.get(model.id) or [Step()]
            i = self._position.get(model.id, 0)
            self._position[model.id] = i + 1
            return steps[min(i, len(steps) - 1)]

    def complete(self, model: Model, request: ChatRequest, timeout_s: float) -> Completion:
        if self.record:
            self.traceparents.append(request.traceparent)
        step = self._next(model)
        if step.delay_s:
            self.sleep(step.delay_s)
        if step.error is not None:
            raise step.error
        return Completion(
            content=None if step.tool_calls else step.text,
            finish_reason="tool_calls" if step.tool_calls else "stop",
            usage=Usage(estimate_input_tokens(request), step.output_tokens),
            provider_model=step.reported_model or model.provider_model_id,
            tool_calls=step.tool_calls,
        )

    def stream(
        self, model: Model, request: ChatRequest, timeout_s: float
    ) -> Iterator[Delta | StreamEnd]:
        if self.record:
            self.traceparents.append(request.traceparent)
        step = self._next(model)
        if step.delay_s:
            self.sleep(step.delay_s)
        if step.error is not None and step.drop_after is None:
            raise step.error
        words = [f"{step.text}-{i} " for i in range(step.chunks)]
        for i, word in enumerate(words):
            if step.drop_after is not None and i == step.drop_after:
                raise step.error or ProviderError("server_error", "stream dropped")
            yield Delta(content=word)
        yield StreamEnd(
            finish_reason="stop",
            usage=Usage(estimate_input_tokens(request), step.output_tokens),
            provider_model=step.reported_model or model.provider_model_id,
        )
