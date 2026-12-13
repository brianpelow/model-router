"""The fault-injection suite (framework section 13, batch 4 acceptance).

Each fault in the batch 4 list is injected against the reference implementations and
must produce the expected codes and records: timeout, throttle storm, mid-stream drop,
state store down, S3 and EFS down, task kill with buffered records, lease contention
with a live original writer, crash after dispatch, and control-plane table unreachable.
"""

import copy
from datetime import timedelta

import pytest
from test_runtime import CLOCK, POLICY_DOC, DownStore, Rig, fails

from model_router.adapters import Step
from model_router.control import ControlEntries, ControlPlaneCache, MemoryControlSource
from model_router.durability import (
    BufferSink,
    EvidenceBuffer,
    Fenced,
    Flusher,
    LeaseTable,
    MemoryObjectStore,
    StoreUnavailable,
    resume_head,
    take_over,
)
from model_router.evidence import ChainWriter, missing_outcomes, verify_chain
from model_router.model import Policy
from model_router.pipeline import StreamFailure, reconcile_expired
from model_router.sinks import EvidenceLog

TTL = 30.0


class Task:
    """One router task with its own buffer lease, as a container on ECS would be."""

    def __init__(self, name, rig, directory, leases, store, writer_id="writer-a", capacity=50):
        self.name, self.rig = name, rig
        self.buffer = EvidenceBuffer(directory, writer_id, capacity, leases)
        self.leases, self.store = leases, store
        self.flusher = Flusher(self.buffer, store, batch_size=7)
        self.token = leases.acquire(writer_id, name, rig.time.t, TTL)
        if self.token is not None:
            take_over(self.buffer, store, self.token)
            epoch, sequence, head = resume_head(self.buffer)
            writer = ChainWriter(writer_id, epoch, sequence, head)
            rig.router.log = EvidenceLog(writer, BufferSink(self.buffer, lambda: self.token))

    def renew(self):
        return self.leases.renew(self.buffer.writer_id, self.name, self.token, self.rig.time.t, TTL)

    def flush(self):
        return self.flusher.flush(self.token)


@pytest.fixture
def durable(tmp_path):
    def make(rig=None, **kwargs):
        rig = rig or Rig()
        leases, store = kwargs.pop("leases", LeaseTable()), kwargs.pop("store", MemoryObjectStore())
        return Task("task-a", rig, tmp_path, leases, store, **kwargs)

    return make


def rig_at(t):
    rig = Rig()
    rig.time.t = t
    return rig


def chain_ok(store):
    records = store.records()
    return verify_chain(records, store.manifests()) == [] and missing_outcomes(records) == []


# ------------------------------------------------------------------ provider faults


@pytest.mark.requirement("FAIL-PROVIDER")
def test_fault_timeout_falls_back_within_the_ranked_set():
    doc = copy.deepcopy(POLICY_DOC)
    rule = next(r for r in doc["rules"] if r["id"] == "code-agent")
    rule["fallback"] = {"max_attempts": 2, "per_attempt_timeout_ms": 5000}
    rig = Rig(doc, script={"m-large": [Step(delay_s=10.0)]})
    result = rig.send()
    assert (result.status, result.served_by) == (200, "m-medium")
    assert set(rig.adapter.calls) <= set(result.decision.ranked)
    outcome = rig.records("outcome")[0]
    assert outcome["attempts"][0]["outcome"] == "timeout"
    assert rig.replays()


@pytest.mark.requirement("THR-CASCADE", "FAIL-PROVIDER")
def test_fault_throttle_storm_is_contained_by_breakers_and_the_retry_budget():
    doc = copy.deepcopy(POLICY_DOC)
    doc["defaults"]["breaker"] = {"error_rate_threshold": 0.5, "window_seconds": 30,
                                  "min_requests": 10}  # fmt: skip
    rig = Rig(doc, script={"m-large": [fails("throttled")], "m-medium": [fails("throttled")]})
    results = [rig.send() for _ in range(100)]
    calls = len(rig.adapter.calls)
    assert all(r.status in (503, 422) for r in results)
    # Without containment every request would call both models: 200 calls.
    assert calls <= 40
    assert rig.router.breakers.is_open("m-large") and rig.router.breakers.is_open("m-medium")
    assert rig.replays()


@pytest.mark.requirement("FAIL-MIDSTREAM")
def test_fault_mid_stream_drop_ends_the_stream_and_is_recorded():
    rig = Rig(script={"m-large": [Step(chunks=5, drop_after=2)]})
    events = list(rig.send(stream=True).events)
    assert events[-1] == StreamFailure(502, "E_STREAM_INTERRUPTED")
    assert rig.adapter.calls == ["m-large"]
    assert rig.records("outcome")[0]["attempts"][0]["outcome"] == "stream_dropped"


@pytest.mark.requirement("FAIL-STATE-STORE")
def test_fault_state_store_down_fails_closed():
    rig = Rig(store=DownStore(Policy.from_dict(POLICY_DOC)))
    assert rig.send().refusal.code == "E_STATE_UNAVAILABLE"
    assert rig.adapter.calls == []


# ------------------------------------------------------------------ evidence path


@pytest.mark.requirement("FAIL-S3", "P5")
def test_fault_s3_down_buffers_then_refuses_when_full_then_drains(durable):
    task = durable(capacity=10)
    task.store.available = False
    statuses = [task.rig.send().status for _ in range(6)]  # two records each
    assert statuses[:5] == [200] * 5 and statuses[5] == 503
    assert task.rig.send().refusal.code == "E_EVIDENCE_UNAVAILABLE"
    assert len(task.rig.adapter.calls) == 5  # nothing dispatched without a record
    with pytest.raises(StoreUnavailable):
        task.flush()
    assert len(task.buffer.pending()) == 10  # nothing lost while S3 was down

    task.store.available = True
    assert task.flush() == 10 and task.buffer.pending() == []
    task.flusher.publish_manifest(task.token, "2026-12-13T12:05:00Z")
    assert task.rig.send().status == 200  # room again
    task.flush()
    task.flusher.publish_manifest(task.token, "2026-12-13T12:06:00Z")
    assert chain_ok(task.store)


@pytest.mark.requirement("FAIL-EFS", "P5")
def test_fault_efs_down_refuses_every_request(durable):
    task = durable()
    assert task.rig.send().status == 200
    task.buffer.available = False
    for _ in range(3):
        result = task.rig.send()
        assert (result.status, result.refusal.code) == (503, "E_EVIDENCE_UNAVAILABLE")
    assert len(task.rig.adapter.calls) == 1
    assert task.rig.store.expired(CLOCK.replace(year=2030)) == []  # holds released


@pytest.mark.requirement("FAIL-TASK-KILL")
def test_fault_task_kill_a_replacement_flushes_under_the_original_chain(durable, tmp_path):
    a = durable()
    a.store.available = False
    for _ in range(4):
        assert a.rig.send().status == 200
    buffered = a.buffer.pending()
    assert len(buffered) == 8
    # Task A is killed: it stops renewing. S3 comes back. Its lease expires.
    a.store.available = True
    a.rig.time.t += TTL + 1
    b = Task("task-b", rig_at(a.rig.time.t), tmp_path, a.leases, a.store)
    assert b.token is not None and b.token > a.token
    assert b.flush() == 8
    b.flusher.publish_manifest(b.token, "2026-12-13T12:10:00Z")
    stored = a.store.records()
    assert {r["writer_id"] for r in stored} == {"writer-a"}
    assert [r["record_sha256"] for r in stored] == [r["record_sha256"] for r in buffered]
    assert chain_ok(a.store)
    # Task B continues the same chain, with no gap and no fork.
    assert b.rig.send().status == 200
    b.flush()
    b.flusher.publish_manifest(b.token, "2026-12-13T12:11:00Z")
    assert chain_ok(a.store) and len(a.store.records()) == 10


@pytest.mark.requirement("FAIL-TASK-KILL", "P5")
def test_fault_lease_contention_with_a_live_original_writer(durable, tmp_path):
    a = durable()
    assert a.rig.send().status == 200
    # While A renews, a replacement cannot take the buffer.
    a.rig.time.t += TTL / 2
    assert a.renew()
    assert a.leases.acquire("writer-a", "task-b", a.rig.time.t, TTL) is None
    # A pauses past its lease (a long GC pause or a partition). B takes over.
    a.rig.time.t += TTL + 1
    b = Task("task-b", rig_at(a.rig.time.t), tmp_path, a.leases, a.store)
    assert b.token == a.token + 1
    # A resumes, unaware. It can neither append nor flush, so it dispatches nothing.
    assert not a.renew()
    calls = len(a.rig.adapter.calls)
    result = a.rig.send()
    assert (result.status, result.refusal.code) == (503, "E_EVIDENCE_UNAVAILABLE")
    assert len(a.rig.adapter.calls) == calls
    with pytest.raises(Fenced):
        a.flush()
    # B owns the chain and flushes it intact.
    b.flush()
    assert b.rig.send().status == 200
    b.flush()
    b.flusher.publish_manifest(b.token, "2026-12-13T12:20:00Z")
    assert chain_ok(a.store)


def test_a_fenced_store_rejects_an_old_token_even_after_the_buffer_check():
    store = MemoryObjectStore()
    store.put("chains/writer-a/1", b"{}", "writer-a", 2)
    with pytest.raises(Fenced):
        store.put("chains/writer-a/2", b"{}", "writer-a", 1)
    with pytest.raises(Fenced):
        store.put("chains/writer-b/1", b"{}", "writer-a", 3)


@pytest.mark.requirement("FAIL-CRASH-AFTER-DISPATCH")
def test_fault_crash_after_dispatch_settles_in_full_and_reconciles(durable):
    class Crash:
        def complete(self, model, payload, timeout_s):
            raise KeyboardInterrupt  # the task dies mid-call: nothing below the call runs

    task = durable()
    task.rig.router.adapters = {"bedrock": Crash()}
    with pytest.raises(KeyboardInterrupt):
        task.rig.send()
    records = task.buffer.pending()
    assert [r["record_type"] for r in records] == ["decision"]
    hold = records[0]["reservation"]["hold"]
    written = reconcile_expired(task.rig.store, task.rig.router.log, CLOCK + timedelta(minutes=5))
    assert written[0]["synthesized"] and written[0]["cost"]["actual"] == pytest.approx(hold)
    assert task.rig.store.spent("t-app", "month", CLOCK) == pytest.approx(hold)
    task.flush()
    task.flusher.publish_manifest(task.token, "2026-12-13T12:30:00Z")
    assert chain_ok(task.store)


# ------------------------------------------------------------------ control plane


def control_rig(source, alarms):
    rig = Rig()
    rig.router.control_plane = ControlPlaneCache(source, 60, rig.time.timer,
                                                 lambda n, d: alarms.append(n))  # fmt: skip
    return rig


@pytest.mark.requirement("FAIL-CONTROL-PLANE")
def test_fault_control_plane_unreachable_serves_on_cached_entries_then_refuses():
    alarms = []
    source = MemoryControlSource(ControlEntries(blocked_models=frozenset({"m-large"})))
    rig = control_rig(source, alarms)
    assert rig.send().served_by == "m-medium"  # the kill switch is applied
    source.available = False
    rig.time.t += 30
    served = rig.send()
    assert served.served_by == "m-medium"  # cached entries, still enforced
    assert alarms == ["control_plane_refresh_failed"]  # on the first failed refresh
    rig.time.t += 31
    refused = rig.send()
    assert (refused.status, refused.refusal.code) == (503, "E_CONTROL_PLANE_UNAVAILABLE")
    assert refused.retry_after_s and alarms == ["control_plane_refresh_failed"]
    source.available = True
    rig.time.t += 10
    assert rig.send().status == 200


def test_a_kill_switch_activation_takes_effect_within_one_refresh():
    source = MemoryControlSource()
    rig = control_rig(source, [])
    assert rig.send().served_by == "m-large"
    source.entries = ControlEntries(blocked_models=frozenset({"m-large"}))
    rig.time.t += 10
    assert rig.send().served_by == "m-medium"


@pytest.mark.requirement("FAIL-CONTROL-PLANE", "FAIL-STATE-STORE")
def test_fail_open_uses_only_fresh_control_plane_entries():
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0].update(fail_mode="open", fail_open_cap=10)
    source = MemoryControlSource(ControlEntries(blocked_models=frozenset({"m-large"})))
    rig = Rig(doc, store=DownStore(Policy.from_dict(doc)))
    rig.router.control_plane = ControlPlaneCache(source, 60, rig.time.timer)
    result = rig.send()
    assert result.served_by == "m-medium"  # fail-open, kill switch still applied
    source.available = False
    rig.time.t += 61
    assert rig.send().refusal.code == "E_CONTROL_PLANE_UNAVAILABLE"


def test_a_revoked_key_is_refused_within_one_refresh():
    from test_server import Server

    from model_router.keys import key_hash

    server = Server()
    source = MemoryControlSource()
    server.rig.router.control_plane = ControlPlaneCache(source, 60, server.rig.time.timer)
    assert server.post().status_code == 200
    source.entries = ControlEntries(revoked_keys=frozenset({key_hash(server.key)}))
    server.rig.time.t += 10
    response = server.post()
    assert response.status_code == 401
    source.available = False
    server.rig.time.t += 61
    assert server.post().status_code == 503
