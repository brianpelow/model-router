"""The request pipeline: decide, reserve, record, dispatch, settle, record.

Framework sections 4.1, 4.2, 6.3 and 6.4, and P3, P4, P5 and P9. Every dependency is
injected (state store, evidence log, adapters, clocks, sleep, randomness and id
sources), so tests run with fakes and no network.

Two clocks are used. `clock` is wall time, read once per request into the snapshot and
the records. `timer` is a monotonic clock for deadlines, timeouts, breakers and retry
budgets. Tests drive both, so every timing rule is exercised deterministically.
"""

from __future__ import annotations

import contextlib
import itertools
import random
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta

from .adapters.base import (
    Completion,
    Delta,
    ProviderError,
    StreamEnd,
    Usage,
    reported_model_matches,
)
from .engine import Decision, Refusal, attempt_order, decide, pin_after
from .evidence import Attempt, ConfigRef, Settlement, decision_record, outcome_record
from .meter import worst_case_cost
from .model import Catalog, Fallback, Model, Policy, Request, Snapshot
from .runtime import AVAILABILITY_FAILURES, Breakers, RetryBudget, backoff_s
from .sinks import EvidenceLog, SinkError
from .state import InMemoryStateStore, StateUnavailable

Dispatcher = Callable[[Model, Request], Attempt]
HOLD_MARGIN = timedelta(seconds=60)
DEFAULT_DEADLINE = timedelta(seconds=120)
FAIL_OPEN_WINDOW_S = 60.0
DEFAULT_RETRY_AFTER_S = 1.0


@dataclass(frozen=True)
class Alarm:
    name: str
    detail: str


@dataclass(frozen=True)
class Result:
    decision_id: str | None
    decision: Decision | None
    status: int
    served_by: str | None = None
    attempts: tuple[Attempt, ...] = ()
    refusal: Refusal | None = None
    completion: Completion | None = None
    retry_after_s: float | None = None
    # Present when the response is a stream. Iterating it dispatches, and settlement and
    # the outcome record happen when it ends, however it ends.
    events: Iterator[StreamStart | Delta | StreamEnd | StreamFailure] | None = None


@dataclass(frozen=True)
class StreamStart:
    """The first event of a stream that has its first token: the model that is serving it."""

    model: str


@dataclass(frozen=True)
class StreamFailure:
    """The last event of a stream that failed after its first token (section 6.3)."""

    status: int
    code: str


def attempt_cost(model: Model, input_tokens: int, output_tokens: int) -> float:
    input_rate, output_rate = model.price.rates_for(input_tokens)
    return (input_tokens * input_rate + output_tokens * output_rate) / 1e6


def price_stale(model: Model, today: date, staleness_days: int) -> bool:
    effective = model.price.effective_date
    return effective is not None and (today - effective).days > staleness_days


class CallableAdapter:
    """Wraps a plain `dispatcher(model, request) -> Attempt`, the batch 3 test interface."""

    def __init__(self, fn: Dispatcher):
        self.fn = fn

    def complete(self, model, payload, timeout_s):
        attempt = self.fn(model, payload)
        usage = Usage(attempt.input_tokens, attempt.output_tokens)
        if attempt.outcome == "ok":
            return Completion("", "stop", usage, attempt.provider_reported_model)
        kind = attempt.outcome if attempt.outcome in AVAILABILITY_FAILURES else "server_error"
        raise ProviderError(kind, "scripted", billed=usage)

    def stream(self, model, payload, timeout_s):
        raise ProviderError("client_error", "the callable dispatcher does not stream")


@dataclass
class _Prepared:
    policy: Policy
    catalog: Catalog
    config: ConfigRef
    request: Request
    payload: object
    decision: Decision
    decision_id: str
    snapshot: Snapshot
    now: datetime
    session: str | None
    order: tuple[str, ...]
    fallback: Fallback
    reservation_id: str | None
    hold: float
    currency: str
    observe: bool
    probes: set[str] = field(default_factory=set)


class Router:
    def __init__(
        self,
        policy: Policy,
        catalog: Catalog,
        config: ConfigRef,
        store: InMemoryStateStore,
        log: EvidenceLog,
        dispatcher: Dispatcher | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        new_id: Callable[[], str] = lambda: str(uuid.uuid4()),
        trace_ids: Callable[[], tuple[str, str]] = lambda: (
            uuid.uuid4().hex,
            uuid.uuid4().hex[:16],
        ),
        *,
        adapters: dict | None = None,
        timer: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rng: Callable[[], float] = random.random,
        alarm: Callable[[Alarm], None] = lambda a: None,
        executor: ThreadPoolExecutor | None = None,
    ):
        self._active = (policy, catalog, config)
        self.store, self.log = store, log
        self.adapters = dict(adapters or {})
        if dispatcher is not None:
            self.adapters.setdefault("*", CallableAdapter(dispatcher))
        self.clock, self.new_id, self.trace_ids = clock, new_id, trace_ids
        self.timer, self.sleep, self.rng, self.alarm = timer, sleep, rng, alarm
        # Real-time guard on provider calls. A call that outlives its timeout is abandoned
        # and recorded as a timeout; any late billing is caught by reconciliation.
        self.executor = executor
        self.breakers = Breakers(policy.breaker)
        self.retries = RetryBudget()
        self._fail_open: dict[str, list[float]] = {}
        self._control = (frozenset(), frozenset())  # last blocked models, disabled tenants

    # ------------------------------------------------------------------ helpers

    def _adapter(self, model: Model):
        adapter = self.adapters.get(model.provider) or self.adapters.get("*")
        if adapter is None:
            raise ProviderError("client_error", f"no adapter for provider {model.provider!r}")
        return adapter

    def _record(self, decision, request, snapshot, decision_id, now, reservation, config=None,
                **kw) -> dict:  # fmt: skip
        trace_id, span_id = self.trace_ids()
        return decision_record(
            decision,
            request,
            snapshot,
            config or self.config,
            decision_id,
            now.isoformat().replace("+00:00", "Z"),
            trace_id,
            span_id,
            reservation,
            **kw,
        )

    def _refuse(self, decision, request, snapshot, decision_id, now, status, code, config, **kw):
        refused = replace(decision, hold=None, refusal=Refusal(status, code, code))
        with contextlib.suppress(SinkError):
            self.log.write(
                self._record(refused, request, snapshot, decision_id, now, None, config, **kw)
            )
        return refused

    def _snapshot(self, policy: Policy, request: Request, session: str | None, now: datetime):
        """The store's snapshot, or a fail-open one, or None to fail closed (section 6.3)."""
        try:
            snap = self.store.snapshot(request.tenant, session, now)
        except StateUnavailable:
            tenant = policy.tenants.get(request.tenant)
            if tenant is None or tenant.fail_mode != "open" or not tenant.fail_open_cap:
                return None
            window = self._fail_open.setdefault(tenant.id, [])
            t = self.timer()
            window[:] = [x for x in window if x > t - FAIL_OPEN_WINDOW_S]
            if len(window) >= tenant.fail_open_cap:
                return None
            window.append(t)
            blocked, disabled = self._control
            snap = Snapshot(
                clock=now,
                budget_remaining=float("inf"),
                blocked_models=blocked,
                disabled_tenants=disabled,
                fail_open=True,
            )
        else:
            self._control = (snap.blocked_models, snap.disabled_tenants)
        return snap

    @staticmethod
    def _state_down() -> Result:
        """Fail closed (section 6.3). No decision could be made, so none is recorded."""
        refusal = Refusal(503, "E_STATE_UNAVAILABLE", "state store unavailable")
        return Result(None, None, 503, refusal=refusal, retry_after_s=DEFAULT_RETRY_AFTER_S)

    # ------------------------------------------------------------------ steps 1 to 10

    def apply(self, policy: Policy, catalog: Catalog, config: ConfigRef) -> None:
        """Swap in a configuration the loader accepted. Requests in flight keep theirs."""
        self.store.set_policy(policy)
        self.breakers.settings = policy.breaker
        self._active = (policy, catalog, config)

    @property
    def policy(self) -> Policy:
        return self._active[0]

    @property
    def catalog(self) -> Catalog:
        return self._active[1]

    @property
    def config(self) -> ConfigRef:
        return self._active[2]

    def _prepare(self, request: Request, payload) -> _Prepared | Result:
        policy, catalog, config = self._active
        now = self.clock()
        session = next(
            (v for k, v in request.headers.items() if k.lower() == "x-route-session"), None
        )
        snapshot = self._snapshot(policy, request, session, now)
        if snapshot is None:
            return self._state_down()
        local_open, probes = self.breakers.unavailable(self.timer())
        snapshot = replace(snapshot, breakers_open=snapshot.breakers_open | local_open)
        decision = decide(request, policy, catalog, snapshot)
        decision_id = self.new_id()

        def done(result: Result) -> Result:
            for model in probes:
                self.breakers.release_probe(model)
            return result

        observe = decision.mode == "observe"
        entitlement_refusal = decision.refusal is not None and decision.refusal.status == 400
        observe_model = request.model_hint if observe else None
        if observe and not entitlement_refusal:
            # Observe mode sends the request where the caller named. Without a catalog model
            # there is nowhere to send it, and the kill switch and catalog blocks still hold,
            # because observe mode relaxes routing, never a revocation (ADR 0014, item 6).
            target = catalog.models.get(observe_model) if observe_model else None
            if (
                target is None
                or target.status == "blocked"
                or (target.id in snapshot.blocked_models)
            ):
                refusal = Refusal(400, "E_BAD_REQUEST", "observe mode needs an unblocked model")
                return done(Result(decision_id, decision, 400, refusal=refusal))
        if decision.refusal is not None and (not observe or entitlement_refusal):
            # A refusal sends nothing out, so P5 holds even if its record is lost.
            with contextlib.suppress(SinkError):
                self.log.write(
                    self._record(decision, request, snapshot, decision_id, now, None, config)
                )
            return done(
                Result(decision_id, decision, decision.refusal.status, refusal=decision.refusal)
            )

        tenant = policy.tenants[request.tenant]
        tokens = request.estimated_input_tokens + decision.attributes["max_tokens"][0]
        try:
            wait = self.store.admit(tenant.id, tokens, now) if not snapshot.fail_open else None
        except StateUnavailable:
            return done(self._state_down())
        if wait is not None:
            refused = self._refuse(
                decision, request, snapshot, decision_id, now, 429, "E_RATE_LIMITED",
                config, rate_limited=True, observe_dispatch=None,
            )  # fmt: skip
            return done(Result(decision_id, refused, 429, refusal=refused.refusal,
                               retry_after_s=wait))  # fmt: skip

        order = (observe_model,) if observe else attempt_order(decision)
        first = catalog.models[order[0]]
        currency = first.price.currency
        fallback = policy.fallback_for(decision.rule_id)
        reservation_id, reservation, hold = None, None, 0.0
        if not observe and not snapshot.fail_open:
            # Step 9: reserve. A concurrent request may have taken the budget since the snapshot.
            reservation_id = self.new_id()
            deadline = timedelta(milliseconds=fallback.total_deadline_ms)
            try:
                reserved = self.store.reserve(
                    request.tenant,
                    decision.hold,
                    reservation_id,
                    now,
                    now + deadline + HOLD_MARGIN,
                    overage=decision.downgraded,
                    first_model=order[0],
                    decision_id=decision_id,
                    currency=currency,
                )
            except StateUnavailable:
                return done(self._state_down())
            if not reserved:
                refused = self._refuse(
                    decision, request, snapshot, decision_id, now, 402, "E_BUDGET",
                    config, reservation_conflict=True,
                )  # fmt: skip
                return done(Result(decision_id, refused, 402, refusal=refused.refusal))
            hold = decision.hold
            reservation = {"reservation_id": reservation_id, "hold": hold, "currency": currency}

        # Step 10: the decision record must be durable before anything is dispatched (P5).
        try:
            self.log.write(
                self._record(
                    decision,
                    request,
                    snapshot,
                    decision_id,
                    now,
                    reservation,
                    config,
                    observe_dispatch=observe_model,
                )
            )
        except SinkError:
            if reservation_id:
                self.store.release(reservation_id)
            refusal = Refusal(503, "E_EVIDENCE_UNAVAILABLE", "decision record not durable")
            return done(Result(decision_id, decision, 503, refusal=refusal,
                               retry_after_s=DEFAULT_RETRY_AFTER_S))  # fmt: skip
        return _Prepared(
            policy, catalog, config, request, payload if payload is not None else request,
            decision, decision_id, snapshot, now, session, order, fallback, reservation_id, hold,
            currency, observe, probes,
        )  # fmt: skip

    # ------------------------------------------------------------------ step 11

    def _call(self, fn, timeout_s: float):
        """Run a provider call under a real-time limit when an executor is configured."""
        if self.executor is None:
            return fn()
        future = self.executor.submit(fn)
        try:
            return future.result(timeout=timeout_s)
        except FutureTimeout as exc:
            future.cancel()
            raise ProviderError("timeout", "attempt exceeded its timeout") from exc

    def _before_attempt(self, p: _Prepared, index: int, previous, deadline: float):
        """Wait before a retry, or return the (status, code) that ends dispatch."""
        if index == 0:
            self.retries.first_attempt(p.request.tenant, self.timer())
            return None
        last_model, last_error = previous
        if last_error.kind not in p.fallback.retry_on:
            if last_error.kind == "client_error":
                return 502, "E_PROVIDER_REJECTED"
            return 503, "E_ALL_UNAVAILABLE"
        tenant = p.policy.tenants[p.request.tenant]
        if not self.retries.try_retry(tenant.id, tenant.retry_budget, self.timer()):
            return 503, "E_ALL_UNAVAILABLE"
        wait = backoff_s(index - 1, p.policy.retry, self.rng)
        next_model = p.catalog.models[p.order[index]]
        if last_error.retry_after_s and next_model.provider == last_model.provider:
            # Retry-After describes the provider that sent it (ADR 0014, item 3).
            wait = max(wait, last_error.retry_after_s)
        if self.timer() + wait >= deadline:
            return 504, "E_DEADLINE"
        if wait > 0:
            self.sleep(wait)
        return None

    def _attempt_timeout(self, p: _Prepared, deadline: float) -> float:
        remaining = deadline - self.timer()
        per = p.fallback.per_attempt_timeout_ms
        return min(remaining, per / 1000) if per else remaining

    def _failed(self, attempts, model: Model, error: ProviderError, started: float) -> None:
        now = self.timer()
        attempts.append(
            Attempt(
                model.id,
                error.kind,
                int((now - started) * 1000),
                error.billed.input_tokens,
                error.billed.output_tokens,
                attempt_cost(model, error.billed.input_tokens, error.billed.output_tokens),
            )
        )
        if error.kind in AVAILABILITY_FAILURES:
            self.breakers.record(model.id, True, now)

    def _run(self, p: _Prepared) -> Result:
        start = self.timer()
        deadline = start + p.fallback.total_deadline_ms / 1000
        attempts: list[Attempt] = []
        served, completion, ending, previous, retry_after = None, None, None, None, None
        for index, model_id in enumerate(p.order):
            ending = self._before_attempt(p, index, previous, deadline)
            if ending is not None:
                break
            model = p.catalog.models[model_id]
            timeout = self._attempt_timeout(p, deadline)
            if timeout <= 0:
                ending = (504, "E_DEADLINE")
                break
            started = self.timer()
            try:
                adapter = self._adapter(model)
                result = self._call(
                    lambda a=adapter, m=model, t=timeout: a.complete(m, p.payload, t), timeout
                )
                if self.timer() - started > timeout:
                    # The call came back after its timeout. Its answer is discarded, but the
                    # provider billed it, so its usage is charged (ADR 0014, item 3).
                    raise ProviderError("timeout", "attempt exceeded its timeout",
                                        billed=result.usage)  # fmt: skip
            except ProviderError as error:
                self._failed(attempts, model, error, started)
                previous = (model, error)
                retry_after = max(retry_after or 0, error.retry_after_s or 0) or retry_after
                continue
            usage = result.usage
            attempt = Attempt(
                model.id, "ok", int((self.timer() - started) * 1000), usage.input_tokens,
                usage.output_tokens, attempt_cost(model, usage.input_tokens, usage.output_tokens),
                result.provider_model,
            )  # fmt: skip
            if not reported_model_matches(model, result.provider_model):
                attempt.outcome = "model_mismatch"
                attempts.append(attempt)
                self.alarm(Alarm("unknown_provider_model",
                                 f"{model.id} reported {result.provider_model!r}"))  # fmt: skip
                ending = (502, "E_MODEL_MISMATCH")
                break
            attempts.append(attempt)
            self.breakers.record(model.id, False, self.timer())
            served, completion = model.id, result
            break
        if served is None and ending is None:
            ending = self._exhausted(previous)
        return self._settle(p, attempts, served, completion, ending, retry_after, streamed=False)

    @staticmethod
    def _exhausted(previous) -> tuple[int, str]:
        if previous is not None and previous[1].kind == "client_error":
            return 502, "E_PROVIDER_REJECTED"
        return 503, "E_ALL_UNAVAILABLE"

    # ------------------------------------------------------------------ step 12

    def _settle(self, p, attempts, served, completion, ending, retry_after, streamed) -> Result:
        for model in p.probes - {a.model for a in attempts}:
            self.breakers.release_probe(model)
        actual = sum(a.cost for a in attempts)
        if p.reservation_id:
            # If the expired-hold reconciler settled this hold while the call ran, settle
            # charges only the difference and this outcome is the true-up (ADR 0013).
            self.store.settle(p.reservation_id, actual)
        elif not p.snapshot.fail_open or actual:
            with contextlib.suppress(StateUnavailable):
                self.store.charge(p.request.tenant, actual, p.now)
        pinned = None
        if not p.observe:
            rule = next(r for r in p.policy.rules if r.id == p.decision.rule_id)
            pinned = pin_after(p.decision, served, rule.affinity)
            if pinned and p.session:
                with contextlib.suppress(StateUnavailable):
                    self.store.set_pin(p.request.tenant, p.session, pinned, p.now)
        today = p.now.astimezone(UTC).date()
        stale = any(
            price_stale(p.catalog.models[a.model], today, p.policy.price_staleness_days)
            for a in attempts
        )
        done = self.clock()
        result = None if served else ending
        # The decision record exists; the completeness check finds a lost outcome.
        with contextlib.suppress(SinkError):
            self.log.write(
                outcome_record(
                    p.decision_id,
                    done.isoformat().replace("+00:00", "Z"),
                    attempts,
                    served,
                    p.decision.delegated_selection,
                    Settlement(reserved=p.hold, actual=actual, currency=p.currency),
                    pinned,
                    result=result,
                    price_stale=stale,
                    streamed=streamed,
                )
            )
        if served:
            return Result(p.decision_id, p.decision, 200, served, tuple(attempts),
                          completion=completion)  # fmt: skip
        status, code = ending
        retryable = status in (503, 504)
        after = (retry_after or DEFAULT_RETRY_AFTER_S) if status == 503 else None
        return Result(
            p.decision_id, p.decision, status, None, tuple(attempts),
            refusal=Refusal(status, code, code), retry_after_s=after if retryable else None,
        )  # fmt: skip

    # ------------------------------------------------------------------ entry points

    def handle(self, request: Request, payload=None) -> Result:
        prepared = self._prepare(request, payload)
        if isinstance(prepared, Result):
            return prepared
        return self._run(prepared)

    def stream(self, request: Request, payload) -> Result:
        """Decide and record now; dispatch as the returned events are consumed.

        Before the first token a failure falls back to the next ranked model, as in
        `handle`. After it, the stream ends with a StreamFailure and nothing is retried
        (section 6.3).
        """
        prepared = self._prepare(request, payload)
        if isinstance(prepared, Result):
            return prepared
        return Result(prepared.decision_id, prepared.decision, 200,
                      events=self._stream(prepared))  # fmt: skip

    def _stream(self, p: _Prepared) -> Iterator[Delta | StreamEnd | StreamFailure]:
        start = self.timer()
        deadline = start + p.fallback.total_deadline_ms / 1000
        attempts: list[Attempt] = []
        served, ending, previous, retry_after = None, None, None, None
        settled = False

        def settle(end):
            nonlocal settled
            settled = True
            return self._settle(p, attempts, served, None, end, retry_after, streamed=True)

        try:
            for index, model_id in enumerate(p.order):
                ending = self._before_attempt(p, index, previous, deadline)
                if ending is not None:
                    break
                model = p.catalog.models[model_id]
                timeout = self._attempt_timeout(p, deadline)
                if timeout <= 0:
                    ending = (504, "E_DEADLINE")
                    break
                started = self.timer()
                ttft = min(timeout, p.fallback.ttft_timeout_ms / 1000)
                try:
                    events = iter(self._adapter(model).stream(model, p.payload, timeout))
                    first = self._call(lambda e=events: next(e), ttft)
                    if self.timer() - started > ttft:
                        raise ProviderError("timeout", "no first token within the TTFT timeout")
                except StopIteration:
                    first = None
                except ProviderError as error:
                    self._failed(attempts, model, error, started)
                    previous = (model, error)
                    retry_after = max(retry_after or 0, error.retry_after_s or 0) or retry_after
                    continue
                # The first token is out. From here nothing is retried.
                served = model.id
                attempt = Attempt(model.id, "unknown", 0)
                attempts.append(attempt)
                yield StreamStart(model.id)
                try:
                    pending = [first] if first is not None else []
                    for event in itertools.chain(pending, events):
                        if isinstance(event, StreamEnd):
                            u = event.usage
                            attempt.input_tokens, attempt.output_tokens = (
                                u.input_tokens, u.output_tokens)  # fmt: skip
                            attempt.cost = attempt_cost(model, u.input_tokens, u.output_tokens)
                            attempt.provider_reported_model = event.provider_model
                            attempt.latency_ms = int((self.timer() - started) * 1000)
                            if not reported_model_matches(model, event.provider_model):
                                attempt.outcome = "model_mismatch"
                                served = None
                                reported = event.provider_model
                                self.alarm(
                                    Alarm("unknown_provider_model", f"{model.id}: {reported!r}")
                                )
                                settle((502, "E_MODEL_MISMATCH"))
                                yield StreamFailure(502, "E_MODEL_MISMATCH")
                                return
                            attempt.outcome = "ok"
                            self.breakers.record(model.id, False, self.timer())
                            settle(None)
                            yield event
                            return
                        yield event
                        if self.timer() > deadline:
                            raise ProviderError("timeout", "stream exceeded the request deadline")
                    raise ProviderError("server_error", "stream ended without a final event")
                except ProviderError as error:
                    attempt.outcome = "stream_dropped"
                    attempt.input_tokens = error.billed.input_tokens
                    attempt.output_tokens = error.billed.output_tokens
                    attempt.cost = self._worst_case(p, model)
                    attempt.latency_ms = int((self.timer() - started) * 1000)
                    self.breakers.record(model.id, True, self.timer())
                    served = None
                    code = "E_DEADLINE" if self.timer() > deadline else "E_STREAM_INTERRUPTED"
                    status = 504 if code == "E_DEADLINE" else 502
                    settle((status, code))
                    yield StreamFailure(status, code)
                    return
            if ending is None:
                ending = self._exhausted(previous)
            settle(ending)
            yield StreamFailure(*ending)
        finally:
            if not settled:
                # The caller went away mid-stream. The provider may bill the whole response,
                # so the attempt is charged at its worst case (ADR 0014, item 5).
                if attempts and attempts[-1].outcome == "unknown":
                    model = p.catalog.models[attempts[-1].model]
                    attempts[-1].cost = self._worst_case(p, model)
                served = None
                settle((502, "E_STREAM_INTERRUPTED"))

    def _worst_case(self, p: _Prepared, model: Model) -> float:
        return worst_case_cost(
            model, p.request.estimated_input_tokens, p.decision.attributes["max_tokens"][0]
        )


def reconcile_expired(store: InMemoryStateStore, log: EvidenceLog, now: datetime) -> list[dict]:
    """Settle holds whose request never reported back, at the full hold (section 4.2).

    A call that may have billed is never left uncharged. Each produces a synthesized
    outcome record with an unknown outcome, trued up later by provider reconciliation.
    """
    written = []
    for hold in store.expired(now):
        store.settle(hold.reservation_id, hold.amount)
        record = outcome_record(
            hold.decision_id,
            now.isoformat().replace("+00:00", "Z"),
            [Attempt(model=hold.first_model, outcome="unknown")],
            None,
            False,
            Settlement(reserved=hold.amount, actual=hold.amount, currency=hold.currency),
            None,
            synthesized=True,
        )
        written.append(log.write(record))
    return written
