"""Batch 4 runtime: retries, deadlines, breakers, retry budgets, rate limits, observe mode,
fail-closed state, unknown provider models, stale prices, streaming and config reloads.

A fake clock drives every timing rule: a scripted provider's delay advances it, and so
does the router's backoff sleep, so each test states exactly how long things took.
"""

import ast
import copy
import itertools
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from conftest import GOLDEN, ROOT, load_yaml

from model_router.adapters import ProviderError, ScriptedAdapter, Step
from model_router.adapters.base import Delta, StreamEnd
from model_router.canonical import estimate_input_tokens, parse_chat_completions
from model_router.cli import load_schema
from model_router.config import ConfigLoader
from model_router.evidence import ChainWriter, ConfigRef, doc_hash, verify_chain
from model_router.model import Catalog, Policy, Request, parse_instant
from model_router.pipeline import Router, StreamFailure, StreamStart
from model_router.replay import replay
from model_router.sinks import EvidenceLog, MemorySink
from model_router.state import InMemoryStateStore, StateUnavailable

POLICY_DOC = load_yaml(GOLDEN / "policy.yaml")
CATALOG_DOC = load_yaml(GOLDEN / "catalog.yaml")
CLOCK = parse_instant("2026-12-13T12:00:00Z")
CODE = {"X-Route-Task": "code", "X-Route-Data-Class": "internal"}


class FakeTime:
    def __init__(self):
        self.t = 1000.0
        self.sleeps: list[float] = []

    def timer(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


class Rig:
    def __init__(self, policy_doc=None, catalog_doc=None, script=None, store=None):
        self.policy_doc = policy_doc or copy.deepcopy(POLICY_DOC)
        self.catalog_doc = catalog_doc or copy.deepcopy(CATALOG_DOC)
        self.policy = Policy.from_dict(self.policy_doc)
        self.catalog = Catalog.from_dict(self.catalog_doc)
        self.time = FakeTime()
        self.adapter = ScriptedAdapter(script or {}, sleep=self.time.sleep)
        self.store = store or InMemoryStateStore(self.policy)
        self.sink = MemorySink()
        self.alarms = []
        ids = (f"00000000-0000-4000-8000-{n:012d}" for n in itertools.count())
        self.router = Router(
            self.policy,
            self.catalog,
            ConfigRef(doc_hash(self.policy_doc), doc_hash(self.catalog_doc), "d" * 40),
            self.store,
            EvidenceLog(ChainWriter("task-1"), self.sink),
            clock=lambda: CLOCK,
            new_id=lambda: next(ids),
            trace_ids=lambda: ("5" * 32, "6" * 16),
            adapters={"bedrock": self.adapter, "openai_compatible": self.adapter},
            timer=self.time.timer,
            sleep=self.time.sleep,
            rng=lambda: 0.5,
            alarm=self.alarms.append,
        )

    def send(self, headers=CODE, tenant="t-app", stream=False, **body):
        payload = parse_chat_completions(
            {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 200,
             "stream": stream, **body}
        )  # fmt: skip
        request = Request(tenant, dict(headers), estimate_input_tokens(payload),
                          payload.max_tokens, payload.model, None,
                          payload.capabilities())  # fmt: skip
        if stream:
            return self.router.stream(request, payload)
        return self.router.handle(request, payload)

    def records(self, kind):
        return [r for r in self.sink.records if r["record_type"] == kind]

    def replays(self):
        return all(
            replay(r, self.policy_doc, self.catalog_doc).matched for r in self.records("decision")
        )


def fails(kind, retry_after=None, billed=(0, 0)):
    from model_router.adapters import Usage

    return Step(error=ProviderError(kind, "scripted", retry_after, Usage(*billed)))


def edit_rule(doc, rule_id, **changes):
    rule = next(r for r in doc["rules"] if r["id"] == rule_id)
    rule.update(changes)
    return doc


# ------------------------------------------------------------------ retries and deadlines


@pytest.mark.requirement("ALG-11", "FAIL-PROVIDER")
def test_a_throttled_model_falls_back_to_the_next_ranked_after_backoff():
    rig = Rig(script={"m-large": [fails("throttled")]})
    result = rig.send()
    assert (result.status, result.served_by) == (200, "m-medium")
    assert rig.adapter.calls == ["m-large", "m-medium"]
    assert rig.time.sleeps == [pytest.approx(0.1)]  # full jitter: 0.5 of the 200 ms base
    outcome = rig.records("outcome")[0]
    assert [a["outcome"] for a in outcome["attempts"]] == ["throttled", "ok"]
    assert rig.replays() and verify_chain(rig.sink.records) == []


@pytest.mark.requirement("ALG-11")
def test_an_outcome_outside_retry_on_ends_dispatch():
    doc = edit_rule(copy.deepcopy(POLICY_DOC), "code-agent",
                    fallback={"max_attempts": 2, "retry_on": ["timeout"]})  # fmt: skip
    rig = Rig(doc, script={"m-large": [fails("throttled")]})
    result = rig.send()
    assert (result.status, result.refusal.code) == (503, "E_ALL_UNAVAILABLE")
    assert rig.adapter.calls == ["m-large"]


def test_a_provider_client_error_is_not_retried_and_is_not_retryable():
    rig = Rig(script={"m-large": [fails("client_error")]})
    result = rig.send()
    assert (result.status, result.refusal.code, result.retry_after_s) == (
        502, "E_PROVIDER_REJECTED", None)  # fmt: skip
    assert rig.adapter.calls == ["m-large"]


@pytest.mark.requirement("FAIL-PROVIDER")
def test_retry_after_applies_only_to_the_provider_that_sent_it():
    rig = Rig(script={"m-large": [fails("throttled", retry_after=3.0)]})
    rig.send()
    assert rig.time.sleeps == [3.0]  # m-medium is on the same provider

    catalog = copy.deepcopy(CATALOG_DOC)
    next(m for m in catalog["models"] if m["id"] == "m-medium")["provider"] = "openai_compatible"
    rig = Rig(catalog_doc=catalog, script={"m-large": [fails("throttled", retry_after=3.0)]})
    rig.send()
    assert rig.time.sleeps == [pytest.approx(0.1)]


@pytest.mark.requirement("ERR-504", "THR-CASCADE")
def test_the_deadline_ends_dispatch_with_504():
    doc = edit_rule(copy.deepcopy(POLICY_DOC), "code-agent",
                    fallback={"max_attempts": 2, "total_deadline_ms": 1000})  # fmt: skip
    rig = Rig(doc, script={"m-large": [Step(delay_s=2.0)]})
    result = rig.send()
    assert (result.status, result.refusal.code, result.retry_after_s) == (504, "E_DEADLINE", None)
    attempt = rig.records("outcome")[0]["attempts"][0]
    assert attempt["outcome"] == "timeout" and attempt["cost"] > 0  # billed, so charged
    assert rig.records("outcome")[0]["result"] == {"status": 504, "code": "E_DEADLINE"}


def test_a_retry_after_longer_than_the_deadline_ends_with_504():
    doc = edit_rule(copy.deepcopy(POLICY_DOC), "code-agent",
                    fallback={"max_attempts": 2, "total_deadline_ms": 2000})  # fmt: skip
    rig = Rig(doc, script={"m-large": [fails("throttled", retry_after=5.0)]})
    assert rig.send().refusal.code == "E_DEADLINE"
    assert rig.adapter.calls == ["m-large"]


def test_a_per_attempt_timeout_moves_on_within_the_deadline():
    doc = edit_rule(copy.deepcopy(POLICY_DOC), "code-agent",
                    fallback={"max_attempts": 2, "per_attempt_timeout_ms": 1000})  # fmt: skip
    rig = Rig(doc, script={"m-large": [Step(delay_s=2.0)]})
    result = rig.send()
    assert (result.status, result.served_by) == (200, "m-medium")


def test_the_real_time_guard_abandons_a_call_that_outlives_its_timeout():
    import threading

    release = threading.Event()

    class Blocking:
        def complete(self, model, payload, timeout_s):
            release.wait(5)
            raise AssertionError("abandoned call returned")

    doc = edit_rule(copy.deepcopy(POLICY_DOC), "code-agent",
                    fallback={"max_attempts": 1, "per_attempt_timeout_ms": 50})  # fmt: skip
    rig = Rig(doc)
    rig.router.adapters = {"bedrock": Blocking()}
    rig.router.executor = ThreadPoolExecutor(2)
    rig.router.timer = __import__("time").monotonic
    result = rig.send()
    release.set()
    assert (result.status, result.refusal.code) == (503, "E_ALL_UNAVAILABLE")
    assert rig.records("outcome")[0]["attempts"][0]["outcome"] == "timeout"


@pytest.mark.requirement("FAIL-ALL-DOWN")
def test_every_eligible_model_down_is_503_with_retry_after_and_nothing_relaxed():
    rig = Rig(script={"m-large": [fails("server_error")], "m-medium": [fails("timeout")]})
    result = rig.send()
    assert (result.status, result.refusal.code) == (503, "E_ALL_UNAVAILABLE")
    assert result.retry_after_s and result.retry_after_s > 0
    assert set(rig.adapter.calls) <= set(rig.records("decision")[0]["ranked"])


@pytest.mark.requirement("THR-CASCADE", "THR-UNBOUNDED")
def test_the_retry_budget_caps_retries_during_a_throttle_storm():
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0]["retry_budget"] = 0.1
    doc["defaults"]["breaker"] = {"error_rate_threshold": 1.0, "window_seconds": 30,
                                  "min_requests": 1000}  # fmt: skip
    rig = Rig(doc, script={"m-large": [fails("throttled")]})
    results = [rig.send() for _ in range(30)]
    retried = [r for r in results if r.served_by == "m-medium"]
    assert len(retried) == 10  # max(10, 0.1 * 30): the floor applies
    assert all(r.status == 503 for r in results if r not in retried)


# ------------------------------------------------------------------ breakers


@pytest.mark.requirement("THR-CASCADE")
def test_a_breaker_opens_then_probes_once_then_closes():
    doc = copy.deepcopy(POLICY_DOC)
    doc["defaults"]["breaker"] = {"error_rate_threshold": 0.5, "window_seconds": 30,
                                  "min_requests": 4}  # fmt: skip
    rig = Rig(doc, script={"m-large": [fails("server_error")] * 4 + [Step()]})
    for _ in range(4):
        rig.send()
    opened = rig.send()
    assert opened.served_by == "m-medium" and "m-large" not in rig.adapter.calls[8:]
    record = rig.records("decision")[-1]
    assert {"model": "m-large", "code": "E_CIRCUIT_OPEN"} in record["eliminated"]
    assert "m-large" in record["state_snapshot"]["breakers_open"]

    rig.time.t += 31  # half-open: one probe
    probe = rig.send()
    assert probe.served_by == "m-large"
    assert not rig.router.breakers.is_open("m-large")
    assert rig.replays()


def test_only_one_request_holds_a_half_open_probe():
    doc = copy.deepcopy(POLICY_DOC)
    doc["defaults"]["breaker"] = {"error_rate_threshold": 0.5, "window_seconds": 30,
                                  "min_requests": 2}  # fmt: skip
    rig = Rig(doc)
    breakers = rig.router.breakers
    breakers.record("m-large", True, 1000.0)
    breakers.record("m-large", True, 1000.0)
    assert "m-large" in breakers.unavailable(1010.0)  # open
    assert "m-large" not in breakers.unavailable(1031.0)  # half-open, probe free
    assert breakers.claim(["m-large"], 1031.0) == ({"m-large"}, set())
    assert "m-large" in breakers.unavailable(1031.0)
    assert breakers.claim(["m-large"], 1031.0) == (set(), {"m-large"})
    breakers.release_probe("m-large")
    assert breakers.claim(["m-large"], 1031.0) == ({"m-large"}, set())


# ------------------------------------------------------------------ rate limits


@pytest.mark.requirement("ERR-429", "THR-UNBOUNDED")
def test_rate_limits_refuse_with_429_and_retry_after_and_replay():
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0]["rate_limits"] = {"requests_per_minute": 2}
    rig = Rig(doc)
    assert [rig.send().status for _ in range(2)] == [200, 200]
    limited = rig.send()
    assert (limited.status, limited.refusal.code) == (429, "E_RATE_LIMITED")
    assert 0 < limited.retry_after_s <= 60
    assert rig.records("decision")[-1]["rate_limited"] is True
    assert rig.replays()


@pytest.mark.requirement("THR-UNBOUNDED")
def test_token_rate_limits_count_input_and_capped_output():
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0]["rate_limits"] = {"tokens_per_minute": 500}
    rig = Rig(doc)
    assert rig.send().status == 200  # about 210 tokens
    assert rig.send().status == 200
    assert rig.send().status == 429


# ------------------------------------------------------------------ observe mode


def observe_policy():
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0].update(mode="observe", review_by="2027-03-01")
    return doc


@pytest.mark.requirement("P9")
def test_observe_mode_records_the_decision_and_sends_where_the_caller_named():
    rig = Rig(observe_policy())
    result = rig.send(model="m-small")
    assert (result.status, result.served_by) == (200, "m-small")
    decision = rig.records("decision")[0]
    assert decision["mode"] == "observe" and decision["observe_dispatch"] == "m-small"
    assert decision["ranked"][0] == "m-large" and "reservation" not in decision
    assert rig.store.spent("t-app", "month", CLOCK) == pytest.approx(
        rig.records("outcome")[0]["cost"]["actual"]
    )
    assert rig.replays()


@pytest.mark.requirement("P9")
def test_observe_mode_still_refuses_entitlement_violations_and_needs_a_model():
    rig = Rig(observe_policy())
    assert rig.send({"X-Route-Task": "classify"}, model="m-small").refusal.code == "E_ENTITLEMENT"
    assert rig.send().refusal.code == "E_BAD_REQUEST"
    assert rig.send(model="m-blocked").refusal.code == "E_BAD_REQUEST"
    rig.store.blocked_models.add("m-small")
    assert rig.send(model="m-small").refusal.code == "E_BAD_REQUEST"
    assert rig.adapter.calls == []


@pytest.mark.requirement("P9")
def test_observe_mode_dispatches_even_when_enforcement_would_refuse():
    doc = observe_policy()
    doc["tenants"][0]["budgets"] = [{"period": "month", "limit": 0.0, "on_exhaust": "reject"}]
    rig = Rig(doc)
    result = rig.send(model="m-medium")
    assert (result.status, result.served_by) == (200, "m-medium")
    assert rig.records("decision")[0]["refusal"] == {"status": 402, "code": "E_BUDGET"}
    assert rig.replays()


# ------------------------------------------------------------------ state store


class DownStore(InMemoryStateStore):
    """Down from the start unless `up` is set."""

    up = False

    def snapshot(self, *args):
        if not self.up:
            raise StateUnavailable("store down")
        return super().snapshot(*args)


@pytest.mark.requirement("FAIL-STATE-STORE")
def test_a_lost_state_store_fails_closed_by_default():
    rig = Rig(store=DownStore(Policy.from_dict(POLICY_DOC)))
    result = rig.send()
    assert (result.status, result.refusal.code) == (503, "E_STATE_UNAVAILABLE")
    assert rig.adapter.calls == [] and rig.sink.records == []


@pytest.mark.requirement("FAIL-STATE-STORE")
def test_a_fail_open_tenant_is_served_up_to_its_cap_and_recorded():
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][0].update(fail_mode="open", fail_open_cap=2)
    store = DownStore(Policy.from_dict(doc))
    rig = Rig(doc, store=store)
    assert rig.send().refusal.code == "E_STATE_UNAVAILABLE"  # never read the kill switch
    store.up = True
    assert rig.send().status == 200
    store.up = False
    assert [rig.send().status for _ in range(3)] == [200, 200, 503]
    decision = rig.records("decision")[1]
    assert decision["state_snapshot"]["fail_open"] is True
    assert decision["state_snapshot"]["budget_remaining"] is None
    assert "reservation" not in decision
    assert rig.replays()
    rig.time.t += 61
    assert rig.send().status == 200


# ------------------------------------------------------------------ provider reports


@pytest.mark.requirement("FAIL-UNKNOWN-MODEL")
def test_a_provider_reporting_a_model_outside_the_catalog_fails_and_alarms():
    rig = Rig(script={"m-large": [Step(reported_model="someone-else-v9")]})
    result = rig.send()
    assert (result.status, result.refusal.code) == (502, "E_MODEL_MISMATCH")
    assert rig.adapter.calls == ["m-large"]  # no fallback: the call already happened
    assert [a.name for a in rig.alarms] == ["unknown_provider_model"]
    outcome = rig.records("outcome")[0]
    assert outcome["provider_reported_model"] == "someone-else-v9"
    assert outcome["cost"]["actual"] > 0


@pytest.mark.requirement("FAIL-PRICE-STALE")
def test_stale_prices_are_served_and_flagged():
    catalog = copy.deepcopy(CATALOG_DOC)
    next(m for m in catalog["models"] if m["id"] == "m-large")["price"]["effective_date"] = (
        "2026-06-01"
    )
    rig = Rig(catalog_doc=catalog)
    assert rig.send().status == 200
    assert rig.records("outcome")[0]["price_stale"] is True
    fresh = Rig()
    fresh.send()
    assert fresh.records("outcome")[0]["price_stale"] is False


@pytest.mark.requirement("PIN-SERVED-MODEL")
def test_the_pin_is_the_model_that_served_after_fallback():
    rig = Rig(script={"m-large": [fails("timeout"), Step()]})
    headers = {**CODE, "X-Route-Session": "s-1"}
    assert rig.send(headers).served_by == "m-medium"
    assert rig.records("outcome")[0]["pin_after"] == "m-medium"
    second = rig.send(headers)
    assert second.served_by == "m-medium" and second.decision.pin == "honored"
    assert rig.replays()


# ------------------------------------------------------------------ streaming


def drain(result):
    return list(result.events)


@pytest.mark.requirement("FAIL-MIDSTREAM")
def test_a_mid_stream_failure_ends_the_stream_and_is_never_retried():
    rig = Rig(script={"m-large": [Step(chunks=4, drop_after=2)]})
    events = drain(rig.send(stream=True))
    assert [type(e) for e in events] == [StreamStart, Delta, Delta, StreamFailure]
    assert events[-1] == StreamFailure(502, "E_STREAM_INTERRUPTED")
    assert rig.adapter.calls == ["m-large"]
    outcome = rig.records("outcome")[0]
    assert outcome["attempts"][0]["outcome"] == "stream_dropped" and outcome["streamed"]
    assert outcome["cost"]["actual"] > 0  # charged at the attempt's worst case


def test_a_stream_that_fails_before_its_first_token_falls_back():
    rig = Rig(script={"m-large": [fails("server_error")]})
    events = drain(rig.send(stream=True))
    assert isinstance(events[-1], StreamEnd) and rig.adapter.calls == ["m-large", "m-medium"]
    assert rig.records("outcome")[0]["served_by"] == "m-medium"


def test_a_slow_first_token_counts_as_a_timeout_and_falls_back():
    doc = edit_rule(copy.deepcopy(POLICY_DOC), "code-agent",
                    fallback={"max_attempts": 2, "ttft_timeout_ms": 500})  # fmt: skip
    rig = Rig(doc, script={"m-large": [Step(delay_s=1.0)]})
    events = drain(rig.send(stream=True))
    assert isinstance(events[-1], StreamEnd)
    assert [a["outcome"] for a in rig.records("outcome")[0]["attempts"]] == ["timeout", "ok"]


def test_a_caller_that_leaves_mid_stream_is_charged_and_recorded():
    rig = Rig()
    result = rig.send(stream=True)
    assert isinstance(next(result.events), StreamStart)
    next(result.events)
    result.events.close()
    outcome = rig.records("outcome")[0]
    assert outcome["result"] == {"status": 502, "code": "E_STREAM_INTERRUPTED"}
    assert outcome["cost"]["actual"] > 0
    assert rig.store.spent("t-app", "month", CLOCK) == pytest.approx(outcome["cost"]["actual"])


def test_a_stream_needs_a_streaming_model():
    catalog = copy.deepcopy(CATALOG_DOC)
    for m in catalog["models"]:
        if m["id"] == "m-large":
            m["capabilities"] = [c for c in m["capabilities"] if c != "streaming"]
    rig = Rig(catalog_doc=catalog)
    result = rig.send(stream=True)
    assert result.decision.ranked == ("m-medium",)
    assert {"model": "m-large", "code": "E_CAPABILITY"} in [
        {"model": e.model, "code": e.code} for e in result.decision.eliminated
    ]
    drain(result)
    assert rig.replays()


# ------------------------------------------------------------------ configuration


@pytest.mark.requirement("FAIL-BAD-CONFIG")
def test_an_invalid_config_is_rejected_and_the_last_known_good_stays():
    alarms = []
    loader = ConfigLoader(load_schema("policy.schema.json"), load_schema("catalog.schema.json"),
                          lambda name, detail: alarms.append(name))  # fmt: skip
    today = CLOCK.date()
    assert loader.load(POLICY_DOC, CATALOG_DOC, today, "a" * 40)
    good = loader.active

    bad = edit_rule(copy.deepcopy(POLICY_DOC), "code-agent", candidates=["m-missing"])
    assert not loader.load(bad, CATALOG_DOC, today, "b" * 40)
    assert loader.active is good and alarms == ["config_rejected"]

    mixed = copy.deepcopy(CATALOG_DOC)
    mixed["models"][0]["price"]["currency"] = "EUR"
    assert not loader.load(POLICY_DOC, mixed, today, "c" * 40)
    assert loader.active is good

    # Time passing is not a reason to reject at runtime: stale prices are served and flagged.
    assert loader.load(POLICY_DOC, CATALOG_DOC, today + timedelta(days=400), "e" * 40)


def test_a_reload_applies_to_new_requests_and_records_the_new_hashes():
    rig = Rig()
    rig.send()
    doc = edit_rule(copy.deepcopy(POLICY_DOC), "code-agent", candidates=["m-medium"])
    new = ConfigRef(doc_hash(doc), doc_hash(CATALOG_DOC), "f" * 40)
    rig.router.apply(Policy.from_dict(doc), rig.catalog, new)
    assert rig.send().served_by == "m-medium"
    first, second = rig.records("decision")
    assert first["policy_sha256"] != second["policy_sha256"] == doc_hash(doc)


# ------------------------------------------------------------------ P6


SDKS = {"fastapi", "starlette", "httpx", "boto3", "botocore", "uvicorn", "openai", "anthropic"}
TRANSPORTS = {"server.py", "openai_compatible.py", "bedrock.py"}


@pytest.mark.requirement("P6")
def test_the_core_imports_no_provider_sdk_or_ingress_framework():
    src = ROOT / "src" / "model_router"
    for path in src.rglob("*.py"):
        if path.name in TRANSPORTS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for name in names:
                assert name.split(".")[0] not in SDKS, f"{path.name} imports {name}"
