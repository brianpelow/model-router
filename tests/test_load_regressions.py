"""Regression tests for the load-test failure of December 30, 2026 (ADR 0020).

The 200 requests per second gate failed on main with no code change: p99 router-added
latency of 1.4 to 3 s against a 25 ms objective. Three causes were found, and each test
here holds one fix in place:

- per-request work that grew with traffic (the rate limiter, the breaker and the hold
  total rescanned their whole windows), so total work grew with the square of the rate;
- worker threads started from the event loop, which stalls for seconds with hundreds of
  threads competing for the interpreter lock;
- one synced append per record, behind one lock.

A fourth cause sat in the load generator itself and is fixed in scripts/loadtest.py.
"""

import threading
import time
from datetime import UTC, datetime, timedelta

from hypothesis import given, settings
from hypothesis import strategies as st
from test_pipeline import POLICY_DOC

from model_router.evidence import ChainWriter, verify_chain
from model_router.model import BreakerSettings, Policy
from model_router.runtime import Breakers
from model_router.server import started_pool
from model_router.sinks import EvidenceLog, FileSink, MemorySink, SinkError
from model_router.state import InMemoryStateStore

T0 = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)


def policy_with(**tenant):
    import copy

    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0].update(tenant)
    return Policy.from_dict(doc)


# ------------------------------------------------------------------ running totals


@settings(max_examples=60, deadline=None)
@given(st.lists(st.tuples(st.integers(0, 90_000), st.integers(1, 5_000)), max_size=60))
def test_the_token_window_total_always_equals_a_recount(events):
    """The running token total must be exactly what summing the window would give."""
    store = InMemoryStateStore(policy_with(rate_limits={"tokens_per_minute": 10**9}))
    elapsed = 0
    for gap_ms, tokens in events:
        elapsed += gap_ms
        now = T0 + timedelta(milliseconds=elapsed)
        assert store.admit("t-app", tokens, now) is None
        window = store._rate["t-app"]
        assert store._rate_tokens["t-app"] == sum(t for _, t in window)


@settings(max_examples=60, deadline=None)
@given(st.lists(st.tuples(st.floats(0, 20), st.booleans()), max_size=80))
def test_the_breaker_failure_count_always_equals_a_recount(events):
    breakers = Breakers(BreakerSettings(error_rate_threshold=1.0, window_seconds=30,
                                        min_requests=10**6))  # fmt: skip
    now = 0.0
    for gap, failed in events:
        now += gap
        breakers.record("m", failed, now)
        b = breakers._state["m"]
        assert b.failures == sum(1 for _, f in b.events if f)


@settings(max_examples=60, deadline=None)
@given(st.lists(st.tuples(st.sampled_from(["reserve", "settle", "release"]),
                          st.floats(0.0001, 0.5)), max_size=60))  # fmt: skip
def test_held_totals_always_equal_a_recount_of_open_holds(ops):
    store = InMemoryStateStore(policy_with(budgets=[
        {"period": "month", "limit": 10**6, "on_exhaust": "reject"},
        {"period": "day", "limit": 10**6, "on_exhaust": "reject"}]))  # fmt: skip
    open_ids: list[str] = []
    for n, (op, amount) in enumerate(ops):
        if op == "reserve" or not open_ids:
            rid = f"r{n}"
            assert store.reserve("t-app", amount, rid, T0, T0 + timedelta(minutes=3),
                                 overage=False, first_model="m", decision_id=rid,
                                 currency="USD")  # fmt: skip
            open_ids.append(rid)
        elif op == "settle":
            store.settle(open_ids.pop(0), amount / 2)
        else:
            store.release(open_ids.pop())
        for i, budget in enumerate(store._policy.tenants["t-app"].budgets):
            from model_router.state import period_key

            key = (i, period_key(budget.period, T0))
            recount = sum(h.amount for h in store._holds.values() if key in h.periods)
            assert abs(store._held("t-app", key)[0] - recount) < 1e-9


def test_admission_cost_does_not_grow_with_the_window():
    """A full minute at 200 requests per second keeps 12,000 entries in the window.
    Admitting one more must not cost more than admitting into an empty window would by
    the factor that a rescan would (the old code was about 12,000 times slower)."""
    store = InMemoryStateStore(policy_with(rate_limits={"tokens_per_minute": 10**12}))
    for i in range(12_000):
        store.admit("t-app", 100, T0 + timedelta(milliseconds=5 * i))
    late = T0 + timedelta(seconds=59.9)
    started = time.perf_counter()
    for _ in range(2_000):
        store.admit("t-app", 1, late)
    per_call = (time.perf_counter() - started) / 2_000
    assert per_call < 200e-6, f"{per_call * 1e6:.0f} us per admission"


# ------------------------------------------------------------------ pre-started pools


def test_every_pool_thread_is_running_before_the_first_request():
    before = threading.active_count()
    pool = started_pool(24, "probe")
    try:
        assert threading.active_count() - before == 24
        names = {t.name for t in threading.enumerate() if t.name.startswith("probe")}
        assert len(names) == 24
        # Work submitted now never starts a thread: the count stays put.
        list(pool.map(lambda x: x, range(200)))
        assert threading.active_count() - before == 24
    finally:
        pool.shutdown(wait=True)


# ------------------------------------------------------------------ group commit


def test_concurrent_writes_commit_in_groups_and_keep_one_intact_chain(tmp_path):
    path = tmp_path / "evidence.jsonl"
    syncs = []

    class CountingSink(FileSink):
        def append_many(self, records):
            syncs.append(len(records))
            time.sleep(0.002)  # a disk that takes a moment to sync
            super().append_many(records)

    log = EvidenceLog(ChainWriter("w"), CountingSink(path))
    results, errors = [], []

    def worker(n):
        for i in range(25):
            try:
                results.append(log.write({"record_type": "decision", "decision_id": f"{n}-{i}"}))
            except Exception as exc:  # pragma: no cover - a failure is the assertion below
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    import json

    on_disk = [json.loads(line) for line in path.read_text().splitlines()]
    assert errors == [] and len(on_disk) == len(results) == 400
    assert verify_chain(on_disk) == []
    assert [r["sequence"] for r in on_disk] == list(range(400))
    assert len(syncs) < 400 and max(syncs) > 1  # records shared syncs
    returned = {r["decision_id"]: r["record_sha256"] for r in results}
    assert all(returned[r["decision_id"]] == r["record_sha256"] for r in on_disk)


def test_a_failed_group_fails_every_record_in_it_and_leaves_the_head(tmp_path):
    class FailsOnce(FileSink):
        failed = False

        def append_many(self, records):
            if not self.failed:
                self.failed = True
                raise OSError(5, "EIO")
            super().append_many(records)

    writer = ChainWriter("w")
    log = EvidenceLog(writer, FailsOnce(tmp_path / "e.jsonl"))
    head = (writer.sequence, writer.head)
    try:
        log.write({"record_type": "decision", "decision_id": "a"})
    except SinkError:
        pass
    else:  # pragma: no cover
        raise AssertionError("the failed group should raise")
    assert (writer.sequence, writer.head) == head
    sealed = log.write({"record_type": "decision", "decision_id": "b"})
    assert sealed["sequence"] == 0


def test_a_sink_that_customizes_single_appends_is_never_batched_around(tmp_path):
    seen = []

    class Custom(FileSink):
        def append(self, record):
            seen.append(record["decision_id"])
            super().append(record)

    log = EvidenceLog(ChainWriter("w"), Custom(tmp_path / "e.jsonl"))
    for i in range(3):
        log.write({"record_type": "decision", "decision_id": str(i)})
    assert seen == ["0", "1", "2"]
    memory = EvidenceLog(ChainWriter("w"), MemorySink())
    memory.write({"record_type": "decision", "decision_id": "x"})
    assert len(memory.sink.records) == 1


def test_settled_holds_are_forgotten_once_no_late_settle_can_reach_them():
    store = InMemoryStateStore(policy_with())
    for i in range(500):
        at = T0 + timedelta(seconds=30 * i)  # 500 requests over about four hours
        rid = f"r{i}"
        store.reserve("t-app", 0.01, rid, at, at + timedelta(minutes=3), overage=False,
                      first_model="m", decision_id=rid, currency="USD")  # fmt: skip
        store.settle(rid, 0.005)
    assert len(store._settled) <= 125  # about an hour's worth, not all 500
    # A late settle for a recent request still gets its true-up.
    store.settle("r499", 0.008)
    assert "r0" not in store._settled
