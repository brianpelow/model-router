"""Property tests: P1, P2, P3 and P8 hold for every generated request, not just the fixtures.

Hypothesis generates requests and snapshots over the golden catalog and policy,
including invalid ones, and checks invariants the framework makes binding.
"""

import copy
from datetime import timedelta

import pytest
from conftest import golden_catalog, golden_policy
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from model_router.engine import POLICY_CODES, attempt_order, decide
from model_router.model import Request, SessionPin, Snapshot, parse_instant

POLICY = golden_policy()
CATALOG = golden_catalog()
MODEL_IDS = sorted(CATALOG.models)
CLOCK = parse_instant("2026-12-13T12:00:00Z")
TASKS = sorted({t for tenant in POLICY.tenants.values() for t in tenant.task_types} | {"unknown"})

requests = st.builds(
    Request,
    tenant=st.sampled_from(sorted(POLICY.tenants) + ["t-nobody"]),
    headers=st.fixed_dictionaries(
        {},
        optional={
            "X-Route-Task": st.sampled_from(TASKS),
            "X-Route-Data-Class": st.sampled_from([*POLICY.data_classes, "secret"]),
            "X-Route-Session": st.sampled_from(["s1", "s2"]),
            "X-Route-Attr-complexity": st.sampled_from(["low", "high"]),
        },
    ),
    estimated_input_tokens=st.integers(min_value=0, max_value=250_000),
    max_tokens=st.one_of(st.none(), st.integers(min_value=1, max_value=20_000)),
    model_hint=st.one_of(st.none(), st.sampled_from([*MODEL_IDS, "unknown-model"])),
    attester=st.one_of(st.none(), st.just("classifier-svc")),
)
snapshots = st.builds(
    Snapshot,
    clock=st.just(CLOCK),
    budget_remaining=st.floats(min_value=0, max_value=100, allow_nan=False),
    breakers_open=st.frozensets(st.sampled_from(MODEL_IDS), max_size=4),
    session_pin=st.one_of(
        st.none(),
        st.builds(
            SessionPin,
            model=st.sampled_from(MODEL_IDS),
            last_used=st.integers(min_value=0, max_value=7200).map(
                lambda s: CLOCK - timedelta(seconds=s)
            ),
        ),
    ),
)
SETTINGS = settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@pytest.mark.requirement("P1")
@SETTINGS
@given(requests, snapshots)
def test_p1_decide_is_deterministic_and_does_not_mutate_inputs(request, snapshot):
    before = copy.deepcopy((request, snapshot))
    first = decide(request, POLICY, CATALOG, snapshot)
    second = decide(request, POLICY, CATALOG, snapshot)
    assert first == second
    assert (request, snapshot) == before


@pytest.mark.requirement("P2", "HINT-ELIMINATED", "PIN-OUTSIDE-RULE")
@SETTINGS
@given(requests, snapshots)
def test_p2_eliminated_and_ranked_partition_the_candidates(request, snapshot):
    d = decide(request, POLICY, CATALOG, snapshot)
    if d.rule_id is None:
        assert d.ranked == () and d.eliminated == ()
        return
    rule = next(r for r in POLICY.rules if r.id == d.rule_id)
    out = {e.model for e in d.eliminated}
    assert out.isdisjoint(d.ranked)
    assert out | set(d.ranked) == set(rule.candidates)
    assert len(d.ranked) == len(set(d.ranked))


@pytest.mark.requirement("P2")
@SETTINGS
@given(requests, snapshots)
def test_p2_hints_and_pins_never_change_eligibility(request, snapshot):
    """Eliminations depend on constraints only. A hint or pin can reorder, never readmit."""
    plain_request = Request(
        tenant=request.tenant,
        headers={k: v for k, v in request.headers.items() if k != "X-Route-Session"},
        estimated_input_tokens=request.estimated_input_tokens,
        max_tokens=request.max_tokens,
        attester=request.attester,
    )
    plain_snapshot = Snapshot(
        clock=snapshot.clock,
        budget_remaining=snapshot.budget_remaining,
        breakers_open=snapshot.breakers_open,
    )
    steered = decide(request, POLICY, CATALOG, snapshot)
    plain = decide(plain_request, POLICY, CATALOG, plain_snapshot)
    assert steered.eliminated == plain.eliminated
    assert set(steered.ranked) == set(plain.ranked)


@pytest.mark.requirement("P3", "THR-OUTAGE-DOWNGRADE")
@SETTINGS
@given(requests, snapshots)
def test_p3_fallback_attempts_stay_inside_the_ranked_set(request, snapshot):
    d = decide(request, POLICY, CATALOG, snapshot)
    attempts = attempt_order(d)
    assert list(attempts) == list(d.ranked[: len(attempts)])
    tenant = POLICY.tenants.get(request.tenant)
    for model_id in attempts:
        model = CATALOG.models[model_id]
        assert d.attributes["data_class"][0] in model.data_classes_allowed
        assert model_id not in snapshot.breakers_open
        assert model.status != "blocked"
        assert set(model.residency) <= tenant.residency
        assert d.worst_case[model_id] <= snapshot.budget_remaining


@pytest.mark.requirement("P8", "THR-CLASS-SPOOF", "ATTR-ENTITLEMENT")
@SETTINGS
@given(requests, snapshots)
def test_p8_callers_cannot_widen_beyond_entitlement(request, snapshot):
    d = decide(request, POLICY, CATALOG, snapshot)
    tenant = POLICY.tenants.get(request.tenant)
    if d.refusal is not None and d.refusal.status == 400:
        return
    assert tenant is not None
    data_class = d.attributes["data_class"][0]
    assert POLICY.class_rank(data_class) <= POLICY.class_rank(POLICY.tenant_max_class(tenant))
    assert d.attributes["task_type"][0] in tenant.task_types
    for model_id in d.ranked:
        assert data_class in CATALOG.models[model_id].data_classes_allowed
        assert set(CATALOG.models[model_id].residency) <= tenant.residency


@pytest.mark.requirement("P8", "ATTR-DEFAULT-CLASS")
@SETTINGS
@given(requests, snapshots)
def test_p8_omitting_the_class_is_never_less_restrictive(request, snapshot):
    """A missing class defaults to the most restrictive class the tenant holds."""
    headers = {k: v for k, v in request.headers.items() if k != "X-Route-Data-Class"}
    no_class = Request(
        tenant=request.tenant,
        headers=headers,
        estimated_input_tokens=request.estimated_input_tokens,
        max_tokens=request.max_tokens,
        model_hint=request.model_hint,
        attester=request.attester,
    )
    d = decide(no_class, POLICY, CATALOG, snapshot)
    if d.refusal is not None and d.refusal.status == 400:
        return
    tenant = POLICY.tenants[request.tenant]
    assert d.attributes["data_class"] == (POLICY.tenant_max_class(tenant), "defaulted")


@pytest.mark.requirement("REFUSAL-STATUS", "HOLD-SIZE", "BOUNDARY-INCLUSIVE")
@SETTINGS
@given(requests, snapshots)
def test_refusals_and_holds_follow_the_rules(request, snapshot):
    d = decide(request, POLICY, CATALOG, snapshot)
    if d.refusal is None:
        assert d.ranked
        assert d.hold == pytest.approx(max(d.worst_case[m] for m in d.ranked) * d.max_attempts)
        assert d.hold <= snapshot.budget_remaining
        return
    assert d.hold is None
    if d.rule_id is None:
        assert d.refusal.status == 400
        return
    if d.ranked:
        # Refused at reservation: the hold for this ranked set would exceed the balance.
        hold = max(d.worst_case[m] for m in d.ranked) * d.max_attempts
        assert (d.refusal.status, d.refusal.code) == (402, "E_BUDGET")
        assert hold > snapshot.budget_remaining
        return
    # Nothing survived. Check each status against its meaning, not against the code's logic.
    status = (d.refusal.status, d.refusal.code)
    if status == (422, "E_NO_ELIGIBLE"):
        assert all(e.code in POLICY_CODES for e in d.eliminated)
    elif status == (402, "E_BUDGET"):
        assert any(e.code == "E_BUDGET" for e in d.eliminated)
        assert not any(e.code == "E_CIRCUIT_OPEN" for e in d.eliminated)
    elif status == (503, "E_ALL_UNAVAILABLE"):
        assert any(e.code == "E_CIRCUIT_OPEN" for e in d.eliminated)
    else:
        pytest.fail(f"unexpected refusal {status}")
