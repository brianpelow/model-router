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
from .canonical import ChatRequest
from .control import ControlEntries, ControlPlaneCache, ControlPlaneStale
from .engine import Decision, Refusal, attempt_order, decide, pin_after
from .evidence import Attempt, ConfigRef, Settlement, decision_record, outcome_record
from .meter import worst_case_cost, worst_case_output
from .model import Catalog, Fallback, Model, Policy, Request, Snapshot
from .runtime import AVAILABILITY_FAILURES, Breakers, RetryBudget, backoff_s
from .sinks import EvidenceLog, SinkError
from .state import InMemoryStateStore, StateUnavailable
from .telemetry import RequestTelemetry, TraceContext, context_for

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
    trace: TraceContext | None = None
    received: float = 0.0
    decision_record: dict | None = None
    added_latency_s: float | None = None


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
        control_plane: ControlPlaneCache | None = None,
        telemetry: Callable[[RequestTelemetry], None] | None = None,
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
        # The kill switch and revocations, read from the control-plane table with an age
        # limit (section 6.3). Without one, the store's own entries are used.
        self.control_plane = control_plane
        # Receives what each request contributes to traces and metrics. Derived from the
        # records, never read back, and a failure here never fails a request (ADR 0018).
        self.telemetry = telemetry
        self.breakers = Breakers(policy.breaker)
        self.retries = RetryBudget()
        self._fail_open: dict[str, list[float]] = {}
        # Last kill-switch entries read from the store, or None if this task never read them.
        self._control: tuple[frozenset[str], frozenset[str]] | None = None

    # ------------------------------------------------------------------ helpers

    def _adapter(self, model: Model):
        adapter = self.adapters.get(model.provider) or self.adapters.get("*")
        if adapter is None:
            raise ProviderError("client_error", f"no adapter for provider {model.provider!r}")
        return adapter

    def _record(self, decision, request, snapshot, decision_id, now, reservation, config=None,
                trace: TraceContext | None = None, **kw) -> dict:  # fmt: skip
        trace_id, span_id = (trace.trace_id, trace.span_id) if trace else self.trace_ids()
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

    def _refuse(self, decision, request, snapshot, decision_id, now, status, code, config,
                trace=None, received=None, **kw):  # fmt: skip
        refused = replace(decision, hold=None, refusal=Refusal(status, code, code))
        with contextlib.suppress(SinkError):
            sealed = self.log.write(
                self._record(
                    refused, request, snapshot, decision_id, now, None, config, trace, **kw
                )  # fmt: skip
            )
            self._emit(trace, received, now, sealed, None, catalog=None)
        return refused

    def _emit(self, trace, received, now, decision_rec, outcome_rec, catalog, attempts=(),
              added=None) -> None:  # fmt: skip
        """Hand one request's telemetry to the exporter. Never raises (ADR 0018)."""
        if self.telemetry is None or trace is None or decision_rec is None:
            return
        with contextlib.suppress(Exception):
            catalog = catalog or self.catalog
            providers = {m.id: (m.provider, m.provider_model_id) for m in catalog.models.values()}
            offsets = [
                max(0.0, (a.started - received)) if a.started is not None else 0.0 for a in attempts
            ]
            self.telemetry(
                RequestTelemetry(
                    context=trace,
                    started_at=now,
                    decision=decision_rec,
                    outcome=outcome_rec,
                    providers=providers,
                    attempt_offsets_s=offsets,
                    attempt_usage_reported=[a.usage_reported for a in attempts],
                    duration_s=max(0.0, self.timer() - received),
                    added_latency_s=added,
                )
            )

    def _snapshot(
        self,
        policy: Policy,
        request: Request,
        session: str | None,
        now: datetime,
        control: ControlEntries | None,
    ):
        """The store's snapshot, or a fail-open one, or None to fail closed (section 6.3)."""
        try:
            snap = self.store.snapshot(request.tenant, session, now)
            if control is not None:
                snap = replace(
                    snap,
                    blocked_models=snap.blocked_models | control.blocked_models,
                    disabled_tenants=snap.disabled_tenants | control.disabled_tenants,
                )
        except StateUnavailable:
            tenant = policy.tenants.get(request.tenant)
            if tenant is None or tenant.fail_mode != "open" or not tenant.fail_open_cap:
                return None
            window = self._fail_open.setdefault(tenant.id, [])
            t = self.timer()
            window[:] = [x for x in window if x > t - FAIL_OPEN_WINDOW_S]
            if len(window) >= tenant.fail_open_cap:
                return None
            if control is not None:
                # The control-plane cache bounds the age of these entries (ADR 0016). They
                # add to the store's last entries and never replace them (ADR 0017, item 5).
                blocked, disabled = control.blocked_models, control.disabled_tenants
                if self._control is not None:
                    blocked, disabled = blocked | self._control[0], disabled | self._control[1]
            elif self._control is None:
                # This task never read the kill switch, and fail-open never applies to
                # revocations (section 6.3, ADR 0015 item 6), so it fails closed.
                return None
            else:
                blocked, disabled = self._control
            window.append(t)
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

    def _prepare(self, request: Request, payload, received: float | None = None):
        policy, catalog, config = self._active
        received = self.timer() if received is None else received
        now = self.clock()
        # Join the caller's trace if it sent one (section 3.4). The router's span becomes
        # the parent of every provider call.
        trace = context_for(getattr(payload, "traceparent", None), self.trace_ids())
        session = next(
            (v for k, v in request.headers.items() if k.lower() == "x-route-session"), None
        )
        control = None
        if self.control_plane is not None:
            try:
                control = self.control_plane.entries()
            except ControlPlaneStale:
                # Past the cache limit every request is refused (section 6.3).
                refusal = Refusal(503, "E_CONTROL_PLANE_UNAVAILABLE", "control plane stale")
                return Result(None, None, 503, refusal=refusal,
                              retry_after_s=DEFAULT_RETRY_AFTER_S)  # fmt: skip
        snapshot = self._snapshot(policy, request, session, now, control)
        if snapshot is None:
            return self._state_down()
        snapshot = replace(
            snapshot, breakers_open=snapshot.breakers_open | self.breakers.unavailable(self.timer())
        )
        decision = decide(request, policy, catalog, snapshot)
        probes: set[str] = set()
        while decision.mode != "observe":
            # A half-open model gets one probe at a time. Claim it for the models this
            # request will try. If another request holds it, treat the model as open and
            # decide again, so the recorded snapshot is the one the decision used
            # (ADR 0015, item 3).
            claimed, lost = self.breakers.claim(attempt_order(decision), self.timer())
            probes |= claimed
            if not lost:
                break
            snapshot = replace(snapshot, breakers_open=snapshot.breakers_open | lost)
            decision = decide(request, policy, catalog, snapshot)
        for model in probes - set(attempt_order(decision)):
            self.breakers.release_probe(model)
        probes &= set(attempt_order(decision))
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
                # Nothing is recorded, so no decision id is returned (Appendix B).
                return done(Result(None, decision, 400, refusal=refusal))
        if decision.refusal is not None and (not observe or entitlement_refusal):
            # A refusal sends nothing out, so P5 holds even if its record is lost.
            with contextlib.suppress(SinkError):
                sealed = self.log.write(
                    self._record(
                        decision, request, snapshot, decision_id, now, None, config, trace
                    )  # fmt: skip
                )
                self._emit(trace, received, now, sealed, None, catalog)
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
                config, trace, received, rate_limited=True, observe_dispatch=None,
            )  # fmt: skip
            return done(Result(decision_id, refused, 429, refusal=refused.refusal,
                               retry_after_s=wait))  # fmt: skip

        order = (observe_model,) if observe else attempt_order(decision)
        if isinstance(payload, ChatRequest):
            # The provider gets the decided max_tokens, capped or defaulted, so spend can
            # never pass the worst case the hold was sized on (ADR 0015, item 1).
            payload = replace(
                payload,
                max_tokens=decision.attributes["max_tokens"][0],
                traceparent=trace.outgoing(),
            )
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
                    config, trace, received, reservation_conflict=True,
                )  # fmt: skip
                return done(Result(decision_id, refused, 402, refusal=refused.refusal))
            hold = decision.hold
            reservation = {"reservation_id": reservation_id, "hold": hold, "currency": currency}

        # Step 10: the decision record must be durable before anything is dispatched (P5).
        try:
            sealed = self.log.write(
                self._record(
                    decision,
                    request,
                    snapshot,
                    decision_id,
                    now,
                    reservation,
                    config,
                    trace,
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
            currency, observe, probes, trace, received, sealed,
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
        wait = backoff_s(index - 1, p.policy.retry, self.rng)
        next_model = p.catalog.models[p.order[index]]
        if last_error.retry_after_s and next_model.provider == last_model.provider:
            # Retry-After describes the provider that sent it (ADR 0014, item 3).
            wait = max(wait, last_error.retry_after_s)
        if self.timer() + wait >= deadline:
            return 504, "E_DEADLINE"
        # The budget is spent only on a retry that will happen (ADR 0015, item 9).
        tenant = p.policy.tenants[p.request.tenant]
        if not self.retries.try_retry(tenant.id, tenant.retry_budget, self.timer()):
            return 503, "E_ALL_UNAVAILABLE"
        if wait > 0:
            self.sleep(wait)
        return None

    def _attempt_timeout(self, p: _Prepared, deadline: float) -> float:
        remaining = deadline - self.timer()
        per = p.fallback.per_attempt_timeout_ms
        return min(remaining, per / 1000) if per else remaining

    def _usage(self, p: _Prepared, model: Model, usage: Usage | None) -> tuple[int, int, bool]:
        """(input, output, reported). Usage the provider did not report is charged at the
        attempt's worst case, so spend is never left uncharged (ADR 0015, item 5)."""
        if usage is not None:
            return usage.input_tokens, usage.output_tokens, True
        out = worst_case_output(model, p.decision.attributes["max_tokens"][0])
        return p.request.estimated_input_tokens, out, False

    def _attempt(self, p, model, outcome, started, usage, reported_model=None) -> Attempt:
        tokens_in, tokens_out, reported = self._usage(p, model, usage)
        return Attempt(
            model.id, outcome, int((self.timer() - started) * 1000), tokens_in, tokens_out,
            attempt_cost(model, tokens_in, tokens_out), reported_model, reported, started,
        )  # fmt: skip

    def _failed(self, p, attempts, model: Model, error: ProviderError, started: float) -> None:
        attempts.append(self._attempt(p, model, error.kind, started, error.billed))
        if error.kind in AVAILABILITY_FAILURES:
            self.breakers.record(model.id, True, self.timer(), probe=model.id in p.probes)

    @staticmethod
    def _unexpected(exc: Exception) -> ProviderError:
        """An adapter raised something other than a ProviderError. That is a defect, but
        the request must still settle and be recorded, so it is treated as a server error
        (ADR 0015, item 2)."""
        return ProviderError("server_error", f"adapter error: {type(exc).__name__}")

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
            if index == 0:
                # Router-added latency ends at the first dispatch (section 6.1).
                p.added_latency_s = started - p.received
            try:
                try:
                    adapter = self._adapter(model)
                    result = self._call(
                        lambda a=adapter, m=model, t=timeout: a.complete(m, p.payload, t), timeout
                    )
                except ProviderError:
                    raise
                except Exception as exc:
                    raise self._unexpected(exc) from exc
                if self.timer() - started > timeout:
                    # The call came back after its timeout. Its answer is discarded, but the
                    # provider billed it, so its usage is charged (ADR 0014, item 3).
                    raise ProviderError("timeout", "attempt exceeded its timeout",
                                        billed=result.usage or Usage())  # fmt: skip
            except ProviderError as error:
                self._failed(p, attempts, model, error, started)
                previous = (model, error)
                retry_after = max(retry_after or 0, error.retry_after_s or 0) or retry_after
                continue
            attempt = self._attempt(p, model, "ok", started, result.usage, result.provider_model)
            if not reported_model_matches(model, result.provider_model):
                attempt.outcome = "model_mismatch"
                attempts.append(attempt)
                self.alarm(Alarm("unknown_provider_model",
                                 f"{model.id} reported {result.provider_model!r}"))  # fmt: skip
                ending = (502, "E_MODEL_MISMATCH")
                break
            attempts.append(attempt)
            self.breakers.record(model.id, False, self.timer(), probe=model.id in p.probes)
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
        # Every probe goes back, whatever happened: a reported result already reset or
        # reopened its breaker, and an unreported one (a mismatch, an abandoned stream)
        # must not keep the breaker open for good (ADR 0015, item 3).
        for model in p.probes:
            self.breakers.release_probe(model)
        actual = sum(a.cost for a in attempts)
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
        recorded = True
        sealed = None
        try:
            sealed = self.log.write(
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
        except SinkError:
            recorded = False
        self._emit(p.trace, p.received, p.now, p.decision_record, sealed, p.catalog, attempts,
                   p.added_latency_s)  # fmt: skip
        if p.reservation_id and recorded:
            # If the expired-hold reconciler settled this hold while the call ran, settle
            # charges only the difference and this outcome is the true-up (ADR 0013).
            try:
                self.store.settle(p.reservation_id, actual)
            except KeyError:
                # The hold was settled and then forgotten, so this request ran far past
                # its deadline. The outcome is recorded; the spend needs reconciling.
                self.alarm(Alarm("late_settle_unmatched", p.reservation_id))
        elif p.reservation_id:
            # The outcome could not be recorded, for example because this task lost its
            # buffer lease mid-call. The hold stays, so the reconciler on whichever task
            # owns the chain now settles it in full and writes the synthesized outcome
            # that makes the record complete (ADR 0017, item 7).
            pass
        elif not p.snapshot.fail_open or actual:
            with contextlib.suppress(StateUnavailable):
                self.store.charge(p.request.tenant, actual, p.now)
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

    def handle(self, request: Request, payload=None, received: float | None = None) -> Result:
        """Route one request. `received` is the timer reading when the ingress got it, so
        router-added latency covers authentication and parsing too (section 6.1)."""
        prepared = self._prepare(request, payload, received)
        if isinstance(prepared, Result):
            return prepared
        return self._run(prepared)

    def stream(self, request: Request, payload, received: float | None = None) -> Result:
        """Decide and record now; dispatch as the returned events are consumed.

        Before the first token a failure falls back to the next ranked model, as in
        `handle`. After it, the stream ends with a StreamFailure and nothing is retried
        (section 6.3).
        """
        prepared = self._prepare(request, payload, received)
        if isinstance(prepared, Result):
            return prepared
        return Result(prepared.decision_id, prepared.decision, 200,
                      events=_StreamEvents(self, prepared))  # fmt: skip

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
                if index == 0:
                    p.added_latency_s = started - p.received
                ttft = min(timeout, p.fallback.ttft_timeout_ms / 1000)
                try:
                    try:
                        events = iter(self._adapter(model).stream(model, p.payload, timeout))
                        first = self._call(lambda e=events: next(e, None), ttft)
                    except ProviderError:
                        raise
                    except Exception as exc:
                        raise self._unexpected(exc) from exc
                    if self.timer() - started > ttft:
                        raise ProviderError("timeout", "no first token within the TTFT timeout")
                except ProviderError as error:
                    self._failed(p, attempts, model, error, started)
                    previous = (model, error)
                    retry_after = max(retry_after or 0, error.retry_after_s or 0) or retry_after
                    continue
                # The first token is out. From here nothing is retried.
                served = model.id
                attempt = Attempt(model.id, "unknown", 0)
                attempts.append(attempt)
                yield StreamStart(model.id)
                try:
                    try:
                        pending = [first] if first is not None else []
                        for event in itertools.chain(pending, events):
                            if isinstance(event, StreamEnd):
                                break
                            yield event
                            if self.timer() > deadline:
                                raise ProviderError("timeout", "stream exceeded the deadline")
                        else:
                            raise ProviderError(
                                "server_error", "stream ended without a final event"
                            )
                    except ProviderError:
                        raise
                    except GeneratorExit:
                        raise
                    except Exception as exc:
                        raise self._unexpected(exc) from exc
                except ProviderError:
                    worst = self._worst_case(p, model)
                    done = self._attempt(p, model, "stream_dropped", started, None)
                    done.cost = worst
                    attempts[-1] = done
                    self.breakers.record(model.id, True, self.timer(), probe=model.id in p.probes)
                    served = None
                    late = self.timer() > deadline
                    status, code = (504, "E_DEADLINE") if late else (502, "E_STREAM_INTERRUPTED")
                    settle((status, code))
                    yield StreamFailure(status, code)
                    return
                end = event
                final = self._attempt(p, model, "ok", started, end.usage, end.provider_model)
                attempts[-1] = final
                if not reported_model_matches(model, end.provider_model):
                    final.outcome = "model_mismatch"
                    served = None
                    self.alarm(Alarm("unknown_provider_model",
                                     f"{model.id}: {end.provider_model!r}"))  # fmt: skip
                    settle((502, "E_MODEL_MISMATCH"))
                    yield StreamFailure(502, "E_MODEL_MISMATCH")
                    return
                self.breakers.record(model.id, False, self.timer(), probe=model.id in p.probes)
                settle(None)
                yield end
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


class _StreamEvents:
    """The events of a decided stream. Nothing is dispatched until the first `next`.

    Closing it, or dropping it, before then dispatches nothing: the hold is released, the
    probes go back and an outcome with no attempts is recorded, so a stream that is never
    read cannot strand budget or keep a breaker open (ADR 0015, item 3).
    """

    def __init__(self, router: Router, prepared: _Prepared):
        self._router, self._prepared = router, prepared
        self._gen = router._stream(prepared)
        self._started = self._closed = False

    def __iter__(self):
        return self

    def __next__(self):
        if self._closed:
            raise StopIteration
        self._started = True
        return next(self._gen)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._started:
            self._gen.close()
        else:
            self._router._settle(self._prepared, [], None, None,
                                 (502, "E_STREAM_INTERRUPTED"), None, streamed=True)  # fmt: skip

    def __del__(self):
        with contextlib.suppress(Exception):
            self.close()


def reconcile_expired(store: InMemoryStateStore, log: EvidenceLog, now: datetime) -> list[dict]:
    """Settle holds whose request never reported back, at the full hold (section 4.2).

    A call that may have billed is never left uncharged. Each produces a synthesized
    outcome record with an unknown outcome, trued up later by provider reconciliation.
    """
    written = []
    store.prune_settled(now)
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
