"""Batch 3 acceptance: records match their schemas, the chain detects tampering and
truncation, and 1,000 generated decisions replay exactly from their records.
"""

import copy
import json
from datetime import timedelta

import pytest
from conftest import GOLDEN, load_yaml
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from jsonschema import Draft202012Validator, FormatChecker

from model_router.cli import load_schema
from model_router.engine import decide
from model_router.evidence import (
    Attempt,
    ChainWriter,
    ConfigRef,
    Settlement,
    decision_record,
    doc_hash,
    outcome_record,
    verify_chain,
)
from model_router.model import (
    Catalog,
    Downgrade,
    Policy,
    Request,
    SessionPin,
    Snapshot,
    parse_instant,
)
from model_router.replay import replay

POLICY_DOC = load_yaml(GOLDEN / "policy.yaml")
CATALOG_DOC = load_yaml(GOLDEN / "catalog.yaml")
POLICY, CATALOG = Policy.from_dict(POLICY_DOC), Catalog.from_dict(CATALOG_DOC)
CONFIG = ConfigRef(doc_hash(POLICY_DOC), doc_hash(CATALOG_DOC), "a" * 40, "#1", ("reviewer",))
CLOCK = parse_instant("2026-12-13T12:00:00Z")
DECISION_V = Draft202012Validator(
    load_schema("decision-record.schema.json"), format_checker=FormatChecker()
)
OUTCOME_V = Draft202012Validator(
    load_schema("outcome-record.schema.json"), format_checker=FormatChecker()
)
MODELS = sorted(CATALOG.models)


def make_record(request, snapshot, n=0, reservation=True):
    d = decide(request, POLICY, CATALOG, snapshot)
    res = (
        {"reservation_id": f"r{n}", "hold": d.hold, "currency": "USD"}
        if reservation and d.hold is not None
        else None
    )
    did = f"00000000-0000-4000-8000-{n:012d}"
    return d, decision_record(
        d, request, snapshot, CONFIG, did, "2026-12-13T12:00:00Z", "0" * 32, "0" * 16, res
    )


def chain_of(records, writer="task-1"):
    w = ChainWriter(writer)
    sealed = []
    for r in records:
        s = w.seal(r)
        w.advance(s)
        sealed.append(s)
    return w, sealed


def sample_chain(n=5):
    req = Request("t-app", {"X-Route-Task": "code", "X-Route-Data-Class": "internal"}, 1000, 1000)
    snap = Snapshot(CLOCK, 50.0)
    return chain_of([make_record(req, snap, i)[1] for i in range(n)])


@pytest.mark.requirement("P5", "ALG-10")
def test_decision_and_outcome_records_match_their_schemas():
    d, rec = make_record(
        Request("t-app", {"X-Route-Task": "code", "X-Route-Data-Class": "internal"}, 1000, 1000),
        Snapshot(CLOCK, 50.0),
    )
    _, (sealed,) = chain_of([rec])
    assert sorted(e.message for e in DECISION_V.iter_errors(sealed)) == []
    out = outcome_record(
        sealed["decision_id"], "2026-12-13T12:00:01Z",
        [Attempt("m-large", "throttled", 40, 1000, 10, 0.01575),
         Attempt("m-medium", "ok", 900, 1000, 250, 0.00675, "example.medium-v1")],
        "m-medium", False, Settlement(d.hold, 0.0225, "USD"), "m-medium",
    )  # fmt: skip
    _, (sealed_out,) = chain_of([out])
    assert sorted(e.message for e in OUTCOME_V.iter_errors(sealed_out)) == []
    assert sealed_out["provider_reported_model"] == "example.medium-v1"
    assert sealed_out["cost"]["released"] == pytest.approx(d.hold - 0.0225)


@pytest.mark.requirement("THR-CONTENT", "P7")
def test_records_carry_routing_inputs_never_content():
    req = Request("t-app", {"X-Route-Task": "code", "Authorization": "Bearer secret",
                            "Content-Type": "application/json"}, 1000, 1000)  # fmt: skip
    _, rec = make_record(req, Snapshot(CLOCK, 50.0))
    text = json.dumps(rec)
    assert "secret" not in text and "Authorization" not in text
    assert set(rec["request"]) == {"headers", "estimated_input_tokens", "max_tokens",
                                   "model_hint", "attester", "capabilities"}  # fmt: skip


@pytest.mark.requirement("CHAIN-TAMPER", "THR-EVIDENCE-TAMPER")
def test_intact_chain_verifies():
    w, chain = sample_chain()
    assert verify_chain(chain, [w.manifest("2026-12-13T12:01:00Z")]) == []


@pytest.mark.requirement("CHAIN-TAMPER", "THR-EVIDENCE-TAMPER")
@pytest.mark.parametrize("attack", ["edit", "rehash", "delete", "reorder", "truncate", "duplicate"])
def test_tampering_and_truncation_are_detected(attack):
    w, chain = sample_chain()
    manifest = w.manifest("2026-12-13T12:01:00Z")
    chain = copy.deepcopy(chain)
    if attack == "edit":
        chain[2]["ranked"] = ["m-medium"]
    elif attack == "rehash":
        # A writer that edits a record and recomputes its hash still breaks the next link.
        from model_router.evidence import record_hash

        chain[2]["ranked"] = ["m-medium"]
        chain[2]["record_sha256"] = record_hash(chain[2])
    elif attack == "delete":
        del chain[2]
    elif attack == "reorder":
        chain[1]["sequence"], chain[3]["sequence"] = chain[3]["sequence"], chain[1]["sequence"]
    elif attack == "truncate":
        chain = chain[:3]
    elif attack == "duplicate":
        chain.append(copy.deepcopy(chain[1]))
    assert verify_chain(chain, [manifest]) != []


def test_truncation_needs_the_manifest_to_be_seen():
    """Without an anchor, a cleanly truncated tail looks like a shorter chain. That is why
    manifests go to immutable storage (section 3.4)."""
    _, chain = sample_chain()
    assert verify_chain(chain[:3]) == []


@pytest.mark.requirement("REPLAY-EXACT")
def test_replay_refuses_a_different_policy_or_catalog():
    _, rec = make_record(
        Request("t-app", {"X-Route-Task": "code"}, 1000, 1000), Snapshot(CLOCK, 50)
    )
    other = copy.deepcopy(POLICY_DOC)
    other["tenants"][0]["budgets"][0]["limit"] = 999
    with pytest.raises(ValueError, match="policy"):
        replay(rec, other, CATALOG_DOC)


@pytest.mark.requirement("REPLAY-EXACT")
def test_replay_detects_a_record_that_no_longer_matches():
    _, rec = make_record(
        Request("t-app", {"X-Route-Task": "code", "X-Route-Data-Class": "internal"}, 1000, 1000),
        Snapshot(CLOCK, 50.0),
    )
    rec["ranked"] = list(reversed(rec["ranked"]))
    result = replay(rec, POLICY_DOC, CATALOG_DOC)
    assert not result.matched and any("ranked" in d for d in result.differences)


requests = st.builds(
    Request,
    tenant=st.sampled_from(["t-app", "t-restricted", "t-nobody"]),
    headers=st.fixed_dictionaries(
        {},
        optional={
            "X-Route-Task": st.sampled_from(
                ["chat", "summarize", "extract", "code", "review", "translate", "classify"]
            ),  # fmt: skip
            "X-Route-Data-Class": st.sampled_from(
                ["public", "internal", "confidential", "restricted"]
            ),  # fmt: skip
            "X-Route-Session": st.just("s1"),
            "X-Route-Attr-complexity": st.sampled_from(["low", "high"]),
        },
    ),
    estimated_input_tokens=st.integers(0, 210_000),
    max_tokens=st.one_of(st.none(), st.integers(1, 20_000)),
    model_hint=st.one_of(st.none(), st.sampled_from(MODELS)),
    attester=st.one_of(st.none(), st.just("classifier-svc")),
)
snapshots = st.builds(
    Snapshot,
    clock=st.integers(0, 400).map(lambda d: CLOCK + timedelta(days=d - 200)),
    budget_remaining=st.floats(0, 60, allow_nan=False),
    breakers_open=st.frozensets(st.sampled_from(MODELS), max_size=3),
    session_pin=st.one_of(st.none(), st.builds(
        SessionPin, model=st.sampled_from(MODELS),
        last_used=st.just(CLOCK - timedelta(minutes=10)))),
    blocked_models=st.frozensets(st.sampled_from(MODELS), max_size=2),
    disabled_tenants=st.frozensets(st.sampled_from(["t-app", "t-restricted"]), max_size=1),
    downgrade=st.one_of(st.none(), st.builds(Downgrade, rule_id=st.just("catch-all"),
                                             overage_remaining=st.floats(0, 5, allow_nan=False))),
)  # fmt: skip


@pytest.mark.requirement("REPLAY-EXACT", "P1")
@settings(max_examples=1000, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(requests, snapshots)
def test_one_thousand_generated_decisions_replay_exactly(request, snapshot):
    """Each decision is recorded, serialized to JSON, parsed back and replayed."""
    _, rec = make_record(request, snapshot)
    _, (sealed,) = chain_of([rec])
    parsed = json.loads(json.dumps(sealed))
    result = replay(parsed, POLICY_DOC, CATALOG_DOC)
    assert result.matched, result.differences
