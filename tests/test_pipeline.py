"""Batch 3 acceptance: the two-phase pipeline.

Dispatch is blocked when the decision record cannot be written (P5), budgets hold
under concurrent requests with fallback (P4), downgrade spends overage, and an
expired hold settles in full with a synthesized outcome.
"""

import copy
import itertools
import threading
import time
from datetime import timedelta

import pytest
from conftest import GOLDEN, load_yaml

from model_router.evidence import Attempt, ChainWriter, ConfigRef, doc_hash, verify_chain
from model_router.model import Catalog, Policy, Request, parse_instant
from model_router.pipeline import Router, reconcile_expired
from model_router.replay import replay
from model_router.sinks import EvidenceLog, FailingSink, FileSink, MemorySink
from model_router.state import Hold, InMemoryStateStore, period_key

POLICY_DOC = load_yaml(GOLDEN / "policy.yaml")
CATALOG_DOC = load_yaml(GOLDEN / "catalog.yaml")
CLOCK = parse_instant("2026-12-13T12:00:00Z")
CODE = {"X-Route-Task": "code", "X-Route-Data-Class": "internal"}


class FakeDispatcher:
    """Scripted provider outcomes. Records every model it was asked to call."""

    def __init__(self, outcomes=None, output_tokens=250, delay=0.0):
        self.outcomes = dict(outcomes or {})
        self.output_tokens = output_tokens
        self.delay = delay
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, model, request):
        with self._lock:
            self.calls.append(model.id)
        if self.delay:
            time.sleep(self.delay)
        outcome = self.outcomes.get(model.id, "ok")
        out = self.output_tokens if outcome in ("ok", "timeout") else 0
        billed_in = request.estimated_input_tokens if outcome in ("ok", "timeout") else 0
        return Attempt(model.id, outcome, 100, billed_in, out,
                       provider_reported_model=model.provider_model_id)  # fmt: skip


def build(policy_doc=POLICY_DOC, sink=None, dispatcher=None, clock=lambda: CLOCK):
    policy, catalog = Policy.from_dict(policy_doc), Catalog.from_dict(CATALOG_DOC)
    store = InMemoryStateStore(policy)
    log = EvidenceLog(ChainWriter("task-1"), sink if sink is not None else MemorySink())
    ids = (f"00000000-0000-4000-8000-{n:012d}" for n in itertools.count())
    lock = threading.Lock()

    def new_id():
        with lock:
            return next(ids)

    config = ConfigRef(doc_hash(policy_doc), doc_hash(CATALOG_DOC), "b" * 40)
    router = Router(policy, catalog, config, store, log, dispatcher or FakeDispatcher(),
                    clock=clock, new_id=new_id,
                    trace_ids=lambda: ("1" * 32, "2" * 16))  # fmt: skip
    return router, store, log


def req(headers=CODE, tokens=1000, max_tokens=1000):
    return Request("t-app", dict(headers), tokens, max_tokens)


@pytest.mark.requirement("P5", "ALG-10", "ALG-12")
def test_happy_path_writes_a_decision_then_an_outcome_linked_and_chained():
    router, store, log = build()
    result = router.handle(req())
    assert result.status == 200 and result.served_by == "m-large"
    decision, outcome = log.sink.records
    assert decision["record_type"] == "decision" and outcome["record_type"] == "outcome"
    assert outcome["decision_id"] == decision["decision_id"]
    assert outcome["prev_record_sha256"] == decision["record_sha256"]
    assert verify_chain(log.sink.records) == []
    assert store.spent("t-app", "month", CLOCK) == pytest.approx(outcome["cost"]["actual"])
    assert replay(decision, POLICY_DOC, CATALOG_DOC).matched


@pytest.mark.requirement("P5", "ERR-503-EVIDENCE", "ALG-10")
def test_dispatch_is_blocked_when_the_decision_record_cannot_be_written():
    dispatcher = FakeDispatcher()
    router, store, _ = build(sink=FailingSink(), dispatcher=dispatcher)
    result = router.handle(req())
    assert (result.status, result.refusal.code) == (503, "E_EVIDENCE_UNAVAILABLE")
    assert dispatcher.calls == []
    assert store.snapshot("t-app", None, CLOCK).budget_remaining == pytest.approx(100.0)


@pytest.mark.requirement("P3", "PIN-SERVED-MODEL")
def test_fallback_is_recorded_and_the_session_pins_the_model_that_served():
    dispatcher = FakeDispatcher({"m-large": "throttled"})
    router, store, log = build(dispatcher=dispatcher)
    result = router.handle(req({**CODE, "X-Route-Session": "s1"}))
    assert dispatcher.calls == ["m-large", "m-medium"]
    outcome = log.sink.records[-1]
    assert [a["outcome"] for a in outcome["attempts"]] == ["throttled", "ok"]
    assert outcome["pin_after"] == "m-medium" and result.served_by == "m-medium"
    assert store.snapshot("t-app", "s1", CLOCK).session_pin.model == "m-medium"


THREADS = 40


class SnapshotBarrierStore(InMemoryStateStore):
    """Every request takes its snapshot before any request reserves, so every snapshot shows
    the whole budget and the reservation is the only thing that can stop an overspend."""

    def __init__(self, policy):
        super().__init__(policy)
        self.barrier = threading.Barrier(THREADS)

    def snapshot(self, *args, **kwargs):
        snap = super().snapshot(*args, **kwargs)
        self.barrier.wait()
        return snap


class CheckFreeStore(SnapshotBarrierStore):
    """Places real holds but skips the fits-the-budget check: the bug reservations exist to
    prevent. Everything else is identical to the store under test."""

    def reserve(self, tenant_id, amount, reservation_id, now, expires_at, overage, first_model,
                decision_id, currency=""):  # fmt: skip
        with self._lock:
            tenant = self._policy.tenants[tenant_id]
            periods = tuple((i, period_key(b.period, now)) for i, b in enumerate(tenant.budgets))
            self._holds[reservation_id] = Hold(reservation_id, tenant_id, amount, periods,
                                               overage, expires_at, first_model, decision_id,
                                               None, currency)  # fmt: skip
            return True


def race(store_cls):
    """Threads race for a budget of 1.0. Every request times out on its first model and
    falls back, and every attempt bills its worst case."""
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0]["budgets"] = [{"period": "month", "limit": 1.0, "on_exhaust": "reject"}]
    dispatcher = FakeDispatcher({"m-large": "timeout"}, output_tokens=1000)
    router, _, log = build(doc, dispatcher=dispatcher)
    router.store = store_cls(router.policy)
    results = []
    pool = [threading.Thread(target=lambda: results.append(router.handle(req())))
            for _ in range(THREADS)]  # fmt: skip
    for t in pool:
        t.start()
    for t in pool:
        t.join()
    return results, router.store, log, doc


@pytest.mark.requirement("P4", "ALG-09", "BUDGET-CONCURRENCY")
def test_concurrent_requests_with_fallback_cannot_exceed_the_budget():
    results, store, log, doc = race(SnapshotBarrierStore)
    served = [r for r in results if r.status == 200]
    refused = [r for r in results if r.status == 402]
    assert len(served) + len(refused) == THREADS
    assert served and refused
    assert store.spent("t-app", "month", CLOCK) <= 1.0 + 1e-9
    records = log.sink.records
    assert verify_chain(records) == []
    conflicts = [r for r in records if r.get("reservation_conflict")]
    # Every snapshot showed the full budget, so every refusal was the reservation's doing.
    assert len(conflicts) == len(refused)
    for record in records:
        if record["record_type"] == "decision":
            assert replay(record, doc, CATALOG_DOC).matched


def test_the_concurrency_test_fails_without_the_reservation_check():
    """Control: the same race against a store that holds but never checks overspends.
    Without this, a passing concurrency test could mean the race never happened."""
    results, store, _, _ = race(CheckFreeStore)
    assert all(r.status == 200 for r in results)
    assert store.spent("t-app", "month", CLOCK) > 1.0


@pytest.mark.requirement("BUDGET-DOWNGRADE")
def test_exhausted_budget_downgrades_then_rejects_when_overage_is_spent():
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0]["budgets"] = [{"period": "month", "limit": 0.0, "on_exhaust": "downgrade",
                                     "downgrade_rule": "summarize-cheap",
                                     "overage_limit": 0.0035}]  # fmt: skip
    router, store, log = build(doc)
    first = router.handle(req({"X-Route-Task": "code", "X-Route-Data-Class": "internal"}))
    assert first.status == 200
    assert first.decision.downgraded and first.decision.rule_id == "summarize-cheap"
    assert first.served_by == "m-small"
    assert log.sink.records[0]["downgraded"] is True
    assert replay(log.sink.records[0], doc, CATALOG_DOC).matched
    second = router.handle(req({"X-Route-Task": "code", "X-Route-Data-Class": "internal"}))
    assert (second.status, second.refusal.code) == (402, "E_BUDGET")


@pytest.mark.requirement("FAIL-CRASH-AFTER-DISPATCH", "P4")
def test_an_expired_hold_settles_in_full_with_a_synthesized_outcome():
    router, store, log = build()
    decision = router.store.reserve("t-app", 0.18, "r-lost", CLOCK, CLOCK + timedelta(minutes=3),
                                    overage=False, first_model="m-large", currency="USD",
                                    decision_id="00000000-0000-4000-8000-000000000999")  # fmt: skip
    assert decision
    assert reconcile_expired(store, log, CLOCK + timedelta(minutes=1)) == []
    written = reconcile_expired(store, log, CLOCK + timedelta(minutes=5))
    assert len(written) == 1
    record = written[0]
    assert record["synthesized"] is True and record["attempts"][0]["outcome"] == "unknown"
    assert record["cost"]["actual"] == pytest.approx(0.18)
    assert store.spent("t-app", "month", CLOCK) == pytest.approx(0.18)


@pytest.mark.requirement("ALG-08", "THR-KILL-SWITCH")
def test_refusals_are_recorded_and_send_nothing():
    dispatcher = FakeDispatcher()
    router, store, log = build(dispatcher=dispatcher)
    store.disabled_tenants.add("t-app")
    result = router.handle(req())
    assert (result.status, result.refusal.code) == (400, "E_ENTITLEMENT")
    assert dispatcher.calls == []
    assert log.sink.records[0]["refusal"] == {"status": 400, "code": "E_ENTITLEMENT"}


def test_every_attempt_failing_settles_actual_spend_and_returns_503():
    dispatcher = FakeDispatcher({"m-large": "server_error", "m-medium": "timeout"})
    router, store, log = build(dispatcher=dispatcher)
    result = router.handle(req())
    assert result.status == 503 and result.served_by is None
    outcome = log.sink.records[-1]
    assert outcome["served_by"] is None and len(outcome["attempts"]) == 2


def test_file_sink_writes_one_durable_line_per_record(tmp_path):
    path = tmp_path / "evidence.jsonl"
    router, _, _ = build(sink=FileSink(path))
    router.handle(req())
    lines = path.read_text().splitlines()
    assert len(lines) == 2
