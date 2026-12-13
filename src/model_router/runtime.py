"""Dispatch-time controls that live in one task: breakers, retry budgets and backoff.

Framework section 6.4. Breakers are per model per task, so they are kept here and
merged into the snapshot; budgets, rate counters and pins are shared and live in the
state store. Every class takes the time as an argument, so tests drive it with a fake
clock and the same inputs always give the same answer.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from .model import BreakerSettings, RetrySettings

# Failures that say a model is unavailable. A client error says the request was wrong,
# so it never opens a breaker (ADR 0014, item 4).
AVAILABILITY_FAILURES = frozenset({"timeout", "throttled", "server_error", "stream_dropped"})
RETRY_WINDOW_S = 60.0
# The floor of the retry budget: a quiet tenant can still retry a few times a minute.
MIN_RETRIES_PER_WINDOW = 10


@dataclass
class _Breaker:
    events: deque = field(default_factory=deque)  # (time, failed)
    opened_at: float | None = None
    probe_out: bool = False


class Breakers:
    """Closed, open, half-open (section 6.4).

    A breaker opens when, over the last `window_seconds`, at least `min_requests` calls
    were made and the failure rate reached `error_rate_threshold`. It stays open for one
    window, then half-opens and lets exactly one probe through. The probe's result
    closes or reopens it.
    """

    def __init__(self, settings: BreakerSettings):
        self.settings = settings
        self._lock = threading.Lock()
        self._state: dict[str, _Breaker] = {}

    def _trim(self, b: _Breaker, now: float) -> None:
        while b.events and b.events[0][0] <= now - self.settings.window_seconds:
            b.events.popleft()

    def record(self, model: str, failed: bool, now: float) -> None:
        with self._lock:
            b = self._state.setdefault(model, _Breaker())
            if b.opened_at is not None:
                # Only the probe reports while a breaker is open or half-open.
                b.probe_out = False
                if failed:
                    b.opened_at = now
                else:
                    self._state[model] = _Breaker()
                return
            b.events.append((now, failed))
            self._trim(b, now)
            total = len(b.events)
            failures = sum(1 for _, f in b.events if f)
            if (
                total >= self.settings.min_requests
                and failures / total >= self.settings.error_rate_threshold
            ):
                b.opened_at = now

    def unavailable(self, now: float, claim_probe: bool = True) -> tuple[frozenset[str], set[str]]:
        """(models to treat as open, probes this caller now holds).

        A half-open breaker is eligible for one request at a time. Claiming the probe here,
        when the snapshot is taken, keeps every other concurrent request from seeing it.
        """
        open_models, claimed = set(), set()
        with self._lock:
            for model, b in self._state.items():
                if b.opened_at is None:
                    continue
                half_open = now - b.opened_at >= self.settings.window_seconds
                if half_open and not b.probe_out and claim_probe:
                    b.probe_out = True
                    claimed.add(model)
                else:
                    open_models.add(model)
        return frozenset(open_models), claimed

    def release_probe(self, model: str) -> None:
        """Give back a probe the request never used."""
        with self._lock:
            b = self._state.get(model)
            if b is not None:
                b.probe_out = False

    def is_open(self, model: str) -> bool:
        with self._lock:
            b = self._state.get(model)
            return b is not None and b.opened_at is not None


class RetryBudget:
    """Caps a tenant's retries at a fraction of its first attempts over the last minute
    (section 6.4), with a small floor so a quiet tenant can still retry."""

    def __init__(self):
        self._lock = threading.Lock()
        self._events: dict[str, deque] = {}  # tenant -> (time, is_retry)

    def _window(self, tenant: str, now: float) -> deque:
        q = self._events.setdefault(tenant, deque())
        while q and q[0][0] <= now - RETRY_WINDOW_S:
            q.popleft()
        return q

    def first_attempt(self, tenant: str, now: float) -> None:
        with self._lock:
            self._window(tenant, now).append((now, False))

    def try_retry(self, tenant: str, fraction: float, now: float) -> bool:
        with self._lock:
            q = self._window(tenant, now)
            firsts = sum(1 for _, r in q if not r)
            retries = len(q) - firsts
            if retries >= max(MIN_RETRIES_PER_WINDOW, fraction * firsts):
                return False
            q.append((now, True))
            return True


def backoff_s(retry_index: int, settings: RetrySettings, rng: Callable[[], float]) -> float:
    """Exponential backoff with full jitter: uniform in [0, min(max, base * 2^n)]."""
    cap = min(settings.backoff_max_ms, settings.backoff_base_ms * (2**retry_index))
    return rng() * cap / 1000.0
