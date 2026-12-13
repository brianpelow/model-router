"""Regression tests for the independent review of batch 4b (ADR 0017).

Each test reproduces one finding with the reviewer's scenario and asserts the fixed
behavior. The finding number is in the test name.
"""

import copy
import os
import threading
import time
from datetime import timedelta

import pytest
from test_faults import TTL, Task, chain_ok, rig_at
from test_runtime import CLOCK, POLICY_DOC, DownStore, Rig

from model_router.adapters import Completion, Usage
from model_router.control import ControlEntries, ControlPlaneCache, MemoryControlSource
from model_router.durability import (
    EvidenceBuffer,
    Fenced,
    Flusher,
    LeaseTable,
    MemoryObjectStore,
    take_over,
)
from model_router.evidence import ChainWriter, missing_outcomes, verify_chain
from model_router.model import Policy
from model_router.pipeline import reconcile_expired
from model_router.sinks import SinkError


def task(tmp_path, **kwargs):
    rig = kwargs.pop("rig", None) or Rig()
    return Task("task-a", rig, tmp_path, LeaseTable(), MemoryObjectStore(), **kwargs)


@pytest.mark.requirement("FAIL-TASK-KILL", "CHAIN-TAMPER")
def test_f1_a_crash_between_put_and_mark_then_more_appends_duplicates_nothing(tmp_path):
    a = task(tmp_path)
    for _ in range(2):
        a.rig.send()
    real = a.buffer.mark_flushed

    def crash(*args):
        raise RuntimeError("crash after put, before mark")

    a.buffer.mark_flushed = crash
    with pytest.raises(RuntimeError):
        a.flush()
    a.buffer.mark_flushed = real
    for _ in range(2):
        a.rig.send()  # appended before the restart
    a.flush()
    a.flusher.publish_manifest(a.token, "2026-12-13T13:00:00Z")
    sequences = [r["sequence"] for r in a.store.records()]
    assert sequences == sorted(set(sequences)) == list(range(8))
    assert chain_ok(a.store)


def test_f1_a_store_object_that_disagrees_with_the_buffer_is_an_integrity_error(tmp_path):
    from model_router.durability import IntegrityError

    a = task(tmp_path)
    a.rig.send()
    a.store.put("chains/writer-a/000001/000000000000.jsonl", b'{"record_sha256": "x"}\n',
                "writer-a", a.token)  # fmt: skip
    with pytest.raises(IntegrityError):
        a.flush()


@pytest.mark.requirement("FAIL-TASK-KILL", "P5")
def test_f2_a_writer_that_loses_its_lease_mid_stream_of_appends_cannot_fork(tmp_path):
    leases, store = LeaseTable(), MemoryObjectStore()
    a_buf = EvidenceBuffer(tmp_path, "writer-a", 10_000, leases)
    a_token = leases.acquire("writer-a", "task-a", 0.0, TTL)
    take_over(a_buf, store, a_token)
    a_writer = ChainWriter("writer-a")
    stop, a_failed = threading.Event(), []

    def a_loop():
        while not stop.is_set():
            sealed = a_writer.seal({"record_type": "decision", "decision_id": "a"})
            try:
                a_buf.append(sealed, a_token)
            except SinkError:
                a_failed.append(sealed["sequence"])
                return
            a_writer.advance(sealed)

    worker = threading.Thread(target=a_loop)
    worker.start()
    time.sleep(0.05)
    # B takes over with its own buffer object on the same files, as another task would.
    b_buf = EvidenceBuffer(tmp_path, "writer-a", 10_000, leases)
    b_token = leases.acquire("writer-a", "task-b", TTL + 1, TTL)
    take_over(b_buf, store, b_token)
    last = b_buf.last_record()
    b_writer = ChainWriter("writer-a", last["chain_epoch"], last["sequence"] + 1,
                           last["record_sha256"])  # fmt: skip
    for _ in range(3):
        sealed = b_writer.seal({"record_type": "decision", "decision_id": "b"})
        b_buf.append(sealed, b_token)
        b_writer.advance(sealed)
    worker.join(5)
    stop.set()
    assert a_failed, "A kept writing after B claimed the buffer"
    records = b_buf.pending()
    assert verify_chain(records) == []
    assert [r["decision_id"] for r in records[-3:]] == ["b", "b", "b"]


def test_f3_concurrent_flushes_cannot_advance_the_mark_twice(tmp_path):
    a = task(tmp_path)
    a.store.available = False
    for _ in range(4):
        a.rig.send()
    a.store.available = True
    second = Flusher(a.buffer, a.store, batch_size=3)
    errors = []

    def run(flusher):
        try:
            flusher.flush(a.token)
        except Fenced as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(f,)) for f in (a.flusher, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    a.flush()
    assert a.buffer.flushed_count() == 8 and a.buffer.pending() == []
    a.flusher.publish_manifest(a.token, "2026-12-13T13:00:00Z")
    assert chain_ok(a.store)


def test_f4_a_stale_owner_cannot_reach_the_store_before_the_new_owner_writes(tmp_path):
    a = task(tmp_path)
    a.store.available = False
    a.rig.send()
    a.store.available = True
    a.rig.time.t += TTL + 1
    b = Task("task-b", rig_at(a.rig.time.t), tmp_path, a.leases, a.store)
    with pytest.raises(Fenced):
        a.flush()  # B has not flushed yet, but the store's fence was raised at takeover
    assert a.store.records() == []
    b.flush()
    assert len(a.store.records()) == 2


def test_f4_a_writer_cannot_create_another_writers_keys():
    store = MemoryObjectStore()
    with pytest.raises(Fenced):
        store.put("chains/writer-a/000001/000000000000.jsonl", b"", "writer-b", 1)


@pytest.mark.requirement("FAIL-STATE-STORE", "FAIL-CONTROL-PLANE")
def test_f5_fail_open_keeps_the_stores_kill_switch_alongside_the_control_plane():
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0].update(fail_mode="open", fail_open_cap=10)
    store = DownStore(Policy.from_dict(doc))
    store.up = True
    store.blocked_models.add("m-large")
    rig = Rig(doc, store=store)
    rig.router.control_plane = ControlPlaneCache(MemoryControlSource(), 60, rig.time.timer)
    assert rig.send().served_by == "m-medium"
    store.up = False
    assert rig.send().served_by == "m-medium"


def test_f6_a_failed_fsync_with_a_failed_rollback_poisons_the_buffer(tmp_path, monkeypatch):
    a = task(tmp_path)
    assert a.rig.send().status == 200
    before = len(a.buffer.pending())

    def broken(fd):
        raise OSError(5, "EIO")

    # Every fsync fails, so the rollback after the failed append cannot be made durable.
    monkeypatch.setattr(os, "fsync", broken)
    assert a.rig.send().status == 503
    monkeypatch.undo()
    assert a.buffer.poisoned
    assert a.rig.send().status == 503  # every later append is refused
    assert len(a.buffer.pending()) == before


@pytest.mark.requirement("FAIL-TASK-KILL", "FAIL-CRASH-AFTER-DISPATCH")
def test_f7_an_outcome_lost_to_a_takeover_is_reconciled_by_the_new_owner(tmp_path):
    a = task(tmp_path)
    b_holder = {}

    class SlowPastTheLease:
        def complete(self, model, payload, timeout_s):
            # While A's call runs, its lease expires and B takes over the buffer.
            a.rig.time.t += TTL + 1
            b_holder["b"] = Task("task-b", rig_at(a.rig.time.t), tmp_path, a.leases, a.store)
            return Completion("ok", "stop", Usage(10, 10), model.provider_model_id)

    a.rig.router.adapters = {"bedrock": SlowPastTheLease()}
    a.rig.send()
    b = b_holder["b"]
    decision = b.buffer.pending()[-1]
    assert decision["record_type"] == "decision"
    assert missing_outcomes(b.buffer.pending()) == [decision["decision_id"]]
    # The hold was left for reconciliation, which the new owner runs on its own chain.
    written = reconcile_expired(a.rig.store, b.rig.router.log, CLOCK + timedelta(minutes=5))
    assert [w["decision_id"] for w in written] == [decision["decision_id"]]
    b.flush()
    b.flusher.publish_manifest(b.token, "2026-12-13T13:00:00Z")
    assert chain_ok(b.store)


def test_f8_a_decision_is_admitted_only_with_room_for_its_outcome(tmp_path):
    a = task(tmp_path, capacity=9)
    a.store.available = False
    statuses = [a.rig.send().status for _ in range(6)]
    assert statuses == [200, 200, 200, 200, 503, 503]
    records = a.buffer.pending()
    assert len(records) == 8 and missing_outcomes(records) == []


def test_f9_a_hanging_control_plane_read_delays_one_request_at_most():
    release = threading.Event()

    class Hanging:
        def read(self):
            release.wait(10)
            return ControlEntries()

    source = MemoryControlSource()
    clock = {"t": 0.0}
    cache = ControlPlaneCache(source, 60, lambda: clock["t"], read_timeout_s=0.2)
    cache.entries()
    cache.source = Hanging()
    clock["t"] = 10
    alarms = []
    cache.alarm = lambda name, detail: alarms.append(name)
    started = time.monotonic()
    cache.entries()  # the refreshing caller waits at most read_timeout_s
    assert time.monotonic() - started < 1.0 and alarms == ["control_plane_refresh_failed"]
    started = time.monotonic()
    cache.entries()  # everyone else is served from the cache at once
    assert time.monotonic() - started < 0.1
    release.set()
