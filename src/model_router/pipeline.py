"""The two-phase request pipeline: decide, reserve, record, dispatch, settle, record.

Framework sections 4.1 steps 9 to 12, 4.2 and P4 and P5. Every dependency is
injected (state store, evidence log, dispatcher, clock and id source), so tests
run with fakes and no network. Batch 4 puts provider adapters and an HTTP front
door around this.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from .engine import Decision, Refusal, attempt_order, decide, pin_after
from .evidence import Attempt, ConfigRef, Settlement, decision_record, outcome_record
from .model import Catalog, Model, Policy, Request
from .sinks import EvidenceLog, SinkError
from .state import InMemoryStateStore

Dispatcher = Callable[[Model, Request], Attempt]
HOLD_MARGIN = timedelta(seconds=60)
DEFAULT_DEADLINE = timedelta(seconds=120)


@dataclass(frozen=True)
class Result:
    decision_id: str
    decision: Decision
    status: int
    served_by: str | None = None
    attempts: tuple[Attempt, ...] = ()
    refusal: Refusal | None = None


def attempt_cost(model: Model, input_tokens: int, output_tokens: int) -> float:
    input_rate, output_rate = model.price.rates_for(input_tokens)
    return (input_tokens * input_rate + output_tokens * output_rate) / 1e6


class Router:
    def __init__(
        self,
        policy: Policy,
        catalog: Catalog,
        config: ConfigRef,
        store: InMemoryStateStore,
        log: EvidenceLog,
        dispatcher: Dispatcher,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        new_id: Callable[[], str] = lambda: str(uuid.uuid4()),
        trace_ids: Callable[[], tuple[str, str]] = lambda: (
            uuid.uuid4().hex,
            uuid.uuid4().hex[:16],
        ),
    ):
        self.policy, self.catalog, self.config = policy, catalog, config
        self.store, self.log, self.dispatch = store, log, dispatcher
        self.clock, self.new_id, self.trace_ids = clock, new_id, trace_ids

    def _record(
        self, decision, request, snapshot, decision_id, now, reservation, conflict=False
    ) -> dict:
        trace_id, span_id = self.trace_ids()
        return decision_record(
            decision,
            request,
            snapshot,
            self.config,
            decision_id,
            now.isoformat().replace("+00:00", "Z"),
            trace_id,
            span_id,
            reservation,
            conflict,
        )

    def handle(self, request: Request) -> Result:
        now = self.clock()
        session = next(
            (v for k, v in request.headers.items() if k.lower() == "x-route-session"), None
        )
        snapshot = self.store.snapshot(request.tenant, session, now)
        decision = decide(request, self.policy, self.catalog, snapshot)
        decision_id = self.new_id()

        if decision.refusal is not None:
            # A refusal sends nothing out, so P5 holds even if its record is lost.
            with contextlib.suppress(SinkError):
                self.log.write(self._record(decision, request, snapshot, decision_id, now, None))
            return Result(decision_id, decision, decision.refusal.status, refusal=decision.refusal)

        # Step 9: reserve. A concurrent request may have taken the budget since the snapshot.
        reservation_id = self.new_id()
        currency = self.catalog.models[decision.ranked[0]].price.currency
        reserved = self.store.reserve(
            request.tenant,
            decision.hold,
            reservation_id,
            now,
            now + DEFAULT_DEADLINE + HOLD_MARGIN,
            overage=decision.downgraded,
            first_model=decision.ranked[0],
            decision_id=decision_id,
            currency=currency,
        )
        if not reserved:
            refused = replace(
                decision, hold=None, refusal=Refusal(402, "E_BUDGET", "reservation failed")
            )
            with contextlib.suppress(SinkError):
                self.log.write(
                    self._record(refused, request, snapshot, decision_id, now, None, True)
                )
            return Result(decision_id, refused, 402, refusal=refused.refusal)

        # Step 10: the decision record must be durable before anything is dispatched (P5).
        reservation = {
            "reservation_id": reservation_id,
            "hold": decision.hold,
            "currency": currency,
        }
        try:
            self.log.write(self._record(decision, request, snapshot, decision_id, now, reservation))
        except SinkError:
            self.store.release(reservation_id)
            refusal = Refusal(503, "E_EVIDENCE_UNAVAILABLE", "decision record not durable")
            return Result(decision_id, decision, 503, refusal=refusal)

        # Step 11: dispatch within the ranked set (P3).
        attempts: list[Attempt] = []
        served = None
        for model_id in attempt_order(decision):
            model = self.catalog.models[model_id]
            attempt = self.dispatch(model, request)
            attempt.model = model_id
            attempt.cost = attempt_cost(model, attempt.input_tokens, attempt.output_tokens)
            attempts.append(attempt)
            if attempt.outcome == "ok":
                served = model_id
                break

        # Step 12: settle and record the outcome. If the expired-hold reconciler settled this
        # hold while the call ran, settle charges only the difference, and this outcome record
        # supersedes the synthesized one as the true-up (ADR 0013, item 2).
        actual = sum(a.cost for a in attempts)
        self.store.settle(reservation_id, actual)
        rule = next(r for r in self.policy.rules if r.id == decision.rule_id)
        pinned = pin_after(decision, served, rule.affinity)
        if pinned and session:
            self.store.set_pin(request.tenant, session, pinned, now)
        settlement = Settlement(reserved=decision.hold, actual=actual, currency=currency)
        done = self.clock()
        # The decision record exists; reconciliation finds the missing outcome.
        with contextlib.suppress(SinkError):
            self.log.write(
                outcome_record(
                    decision_id,
                    done.isoformat().replace("+00:00", "Z"),
                    attempts,
                    served,
                    decision.delegated_selection,
                    settlement,
                    pinned,
                )
            )
        status = 200 if served else 503
        refusal = None if served else Refusal(503, "E_ALL_UNAVAILABLE", "every attempt failed")
        return Result(decision_id, decision, status, served, tuple(attempts), refusal)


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
