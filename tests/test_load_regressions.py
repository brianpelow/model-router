"""Regression tests for the load-test failure of December 30, 2026 (ADR 0020).

The 200 requests per second gate failed on main with no code change: p99 router-added
latency of 1.4 to 3 s against a 25 ms objective. Three causes were found, and each test
here holds one fix in place, and the later tests hold the fixes from the independent
review of this change:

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


def hold(store, rid, at, ttl):
    store.reserve("t-app", 0.10, rid, at, at + ttl, overage=False,
                  first_model="m", decision_id=rid, currency="USD")  # fmt: skip


def test_a_long_deadline_never_evicts_a_short_hold_that_still_needs_its_true_up():
    """Review finding 4: pruning went by the newest settled hold, so one long-deadline
    hold evicted every short one at once and the late settle raised KeyError."""
    store = InMemoryStateStore(policy_with())
    hold(store, "short", T0, timedelta(seconds=120))
    hold(store, "long", T0, timedelta(hours=2))
    expired_at = T0 + timedelta(seconds=121)
    assert [h.reservation_id for h in store.expired(expired_at)] == ["short"]
    store.settle("short", 0.10)  # the reconciler charges the full hold
    store.settle("long", 0.02)  # a long-deadline request finishes early
    store.prune_settled(expired_at)
    assert store.settle("short", 0.03) is None  # the late true-up still lands
    assert abs(store.spent("t-app", "month", expired_at) - 0.05) < 1e-9


def test_settled_holds_are_forgotten_by_clock_time_and_expiry_order():
    store = InMemoryStateStore(policy_with())
    hold(store, "keeper", T0, timedelta(hours=4))  # one long hold settled first
    store.settle("keeper", 0.01)
    for i in range(500):
        at = T0 + timedelta(seconds=30 * i)  # 500 requests over about four hours
        hold(store, f"r{i}", at, timedelta(minutes=3))
        store.settle(f"r{i}", 0.005)
    end = T0 + timedelta(seconds=30 * 500)
    store.prune_settled(end)
    # Only holds that expired within the last SETTLED_RETENTION are kept, whatever
    # order they were settled in: the long hold settled first does not pin the rest.
    assert "r0" not in store._settled and "r499" in store._settled
    assert len(store._settled) <= 40
    assert "keeper" in store._settled  # it expires at T0 + 4 h, inside the window


def test_the_pipeline_alarms_instead_of_failing_when_a_late_settle_has_no_hold():
    from test_runtime import Rig

    rig = Rig()
    alarms = []
    rig.router.alarm = alarms.append
    rig.router.store.settle = lambda rid, actual: (_ for _ in ()).throw(KeyError(rid))
    result = rig.send()
    assert result.status == 200
    assert [a.name for a in alarms] == ["late_settle_unmatched"]


# ------------------------------------------------------------------ group failures


class Gate(FileSink):
    """A file sink whose first group commit waits until released, so the test can line
    up a known group of writers behind it."""

    def __init__(self, path, fail_second=False):
        super().__init__(path)
        self.entered, self.release = threading.Event(), threading.Event()
        self.calls, self.fail_second = 0, fail_second

    def append_many(self, records):
        self.calls += 1
        if self.calls == 1:
            self.entered.set()
            self.release.wait(5)
        elif self.calls == 2 and self.fail_second:
            raise OSError(5, "EIO")
        super().append_many(records)


def line_up(log, sink, records):
    """Commit one record, hold its commit open, queue `records` behind it, then release.
    Returns each queued writer's result or exception, in order."""
    first = threading.Thread(
        target=log.write, args=({"record_type": "decision", "decision_id": "first"},)
    )
    first.start()
    assert sink.entered.wait(5)
    out = [None] * len(records)

    def run(i, record):
        try:
            out[i] = log.write(record)
        except BaseException as exc:
            out[i] = exc

    threads = [threading.Thread(target=run, args=(i, r)) for i, r in enumerate(records)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 5
    while len(log._queue) < len(records) and time.monotonic() < deadline:
        time.sleep(0.001)
    assert len(log._queue) == len(records)
    sink.release.set()
    for t in [first, *threads]:
        t.join(5)
    return out


def test_a_failed_group_of_writers_fails_every_writer_and_writes_nothing(tmp_path):
    """Review finding 3: the old test never formed a group."""
    import json

    path = tmp_path / "e.jsonl"
    sink = Gate(path, fail_second=True)
    writer = ChainWriter("w")
    log = EvidenceLog(writer, sink)
    out = line_up(log, sink, [{"record_type": "decision", "decision_id": str(i)} for i in range(4)])
    assert all(isinstance(r, SinkError) for r in out), out
    assert [json.loads(x)["decision_id"] for x in path.read_text().splitlines()] == ["first"]
    assert writer.sequence == 1  # the head still points at the one durable record
    after = log.write({"record_type": "decision", "decision_id": "next"})
    assert after["sequence"] == 1
    assert verify_chain([json.loads(x) for x in path.read_text().splitlines()]) == []


def test_a_record_that_cannot_be_sealed_fails_alone_and_the_rest_commit(tmp_path):
    """Review finding 1 (critical): a seal error used to make the other writers in its
    group return None, which the pipeline took as a durable record."""
    import json

    path = tmp_path / "e.jsonl"
    sink = Gate(path)
    log = EvidenceLog(ChainWriter("w"), sink)
    records = [
        {"record_type": "decision", "decision_id": "a"},
        {"record_type": "decision", "decision_id": "bad", "x": {1, 2}},  # not serializable
        {"record_type": "decision", "decision_id": "c"},
    ]
    out = line_up(log, sink, records)
    assert isinstance(out[1], TypeError)
    assert isinstance(out[0], dict) and isinstance(out[2], dict)
    on_disk = [json.loads(x) for x in path.read_text().splitlines()]
    assert [r["decision_id"] for r in on_disk] == ["first", "a", "c"]
    assert verify_chain(on_disk) == []
    assert [out[0]["record_sha256"], out[2]["record_sha256"]] == [
        r["record_sha256"] for r in on_disk[1:]
    ]


def test_a_write_never_returns_without_a_durable_record():
    from model_router.sinks import _Pending

    entry = _Pending({})
    entry.done = True  # done, but neither sealed nor failed
    try:
        EvidenceLog._result(entry)
    except SinkError:
        pass
    else:  # pragma: no cover
        raise AssertionError("an unsealed entry must not read as success")


# ------------------------------------------------------------------ pools and probes


def test_both_pools_start_with_the_app_and_stop_with_it():
    """Review finding 5: the dispatch pool outlived the app."""
    from fastapi.testclient import TestClient
    from test_runtime import Rig

    from model_router.keys import KeyStore
    from model_router.server import create_app

    rig = Rig()
    before = {t.ident for t in threading.enumerate()}
    app = create_app(rig.router, KeyStore(), max_concurrency=8)
    assert not [t for t in threading.enumerate() if t.ident not in before]  # nothing yet
    with TestClient(app) as client:
        started = [t.name for t in threading.enumerate() if t.ident not in before]
        assert sum(n.startswith("dispatch") for n in started) == 8
        assert sum(n.startswith("request") for n in started) == 8
        assert client.get("/healthz").status_code == 200
    time.sleep(0.2)
    left = [t.name for t in threading.enumerate() if t.ident not in before and t.is_alive()]
    assert not [n for n in left if n.startswith(("dispatch", "request"))], left


def test_the_health_probe_never_uses_the_framework_thread_pool():
    """Review finding 6: a sync /healthz ran on anyio's pool, which retires idle threads
    and starts new ones from the event loop."""
    import inspect

    from test_runtime import Rig

    from model_router.keys import KeyStore
    from model_router.server import create_app

    app = create_app(Rig().router, KeyStore(), max_concurrency=2)
    route = next(r for r in app.routes if getattr(r, "path", "") == "/healthz")
    assert inspect.iscoroutinefunction(route.endpoint)
