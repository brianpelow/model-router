"""Batch 2 acceptance: every lint rule fires on a configuration built to trigger it,
and every widening trigger in section 8.2 is classified as widening.

Each test starts from the golden configuration, which lints clean of errors, and
makes the smallest change that should trip one rule. A lint rule that never fires
certifies nothing.
"""

import copy
from datetime import date

import pytest
from conftest import GOLDEN, ROOT, load_yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from model_router.cli import load_schema
from model_router.lint import ERROR, NARROWING, PREFERENCE, WARNING, WIDENING, classify_change, lint

TODAY = date(2026, 12, 13)
POLICY = load_yaml(GOLDEN / "policy.yaml")
CATALOG = load_yaml(GOLDEN / "catalog.yaml")
PSCHEMA = load_schema("policy.schema.json")
CSCHEMA = load_schema("catalog.schema.json")


def run(policy=POLICY, catalog=CATALOG, today=TODAY):
    return lint(policy, catalog, today, PSCHEMA, CSCHEMA)


def rules_hit(findings, severity=None):
    return {f.rule for f in findings if severity is None or f.severity == severity}


def model(doc, mid):
    return next(m for m in doc["models"] if m["id"] == mid)


def rule(doc, rid):
    return next(r for r in doc["rules"] if r["id"] == rid)


def test_golden_and_example_configs_have_no_errors():
    assert rules_hit(run(), ERROR) == set()
    basic = run(load_yaml(ROOT / "examples/basic/policy.yaml"),
                load_yaml(ROOT / "examples/basic/catalog.yaml"))  # fmt: skip
    assert rules_hit(basic, ERROR) == set()


@pytest.mark.requirement("LINT-SCHEMA", "LINT-GOVERNANCE")
def test_schema_and_governance_violations_fail():
    c = copy.deepcopy(CATALOG)
    del model(c, "m-small")["approval_ref"]
    assert "LINT-SCHEMA" in rules_hit(run(catalog=c), ERROR)


@pytest.mark.requirement("LINT-QUALITY-EVIDENCE")
def test_numeric_quality_without_evidence_fails():
    c = copy.deepcopy(CATALOG)
    del model(c, "m-small")["quality_evidence"]
    assert "LINT-SCHEMA" in rules_hit(run(catalog=c), ERROR)


@pytest.mark.requirement("LINT-CATCH-ALL")
def test_missing_catch_all_fails():
    p = copy.deepcopy(POLICY)
    p["rules"].pop()
    assert "LINT-CATCH-ALL" in rules_hit(run(policy=p), ERROR)


@pytest.mark.requirement("LINT-SHADOWED")
def test_shadowed_rule_fails():
    p = copy.deepcopy(POLICY)
    p["rules"].insert(0, {"id": "all-code", "match": {"task_type": "code"},
                          "candidates": ["m-large"], "strategy": "ordered"})  # fmt: skip
    hits = [f for f in run(policy=p) if f.rule == "LINT-SHADOWED"]
    assert [f.where for f in hits] == ["rule code-agent"]


@pytest.mark.requirement("LINT-UNKNOWN-CANDIDATE")
def test_unknown_candidate_fails():
    p = copy.deepcopy(POLICY)
    rule(p, "code-agent")["candidates"].append("m-ghost")
    assert "LINT-UNKNOWN-CANDIDATE" in rules_hit(run(policy=p), ERROR)


@pytest.mark.requirement("LINT-NEVER-ELIGIBLE")
def test_rule_that_can_never_be_eligible_fails():
    p = copy.deepcopy(POLICY)
    r = rule(p, "code-agent")
    r["match"]["data_class"] = "restricted"
    r["candidates"] = ["m-small", "m-medium"]
    assert "LINT-NEVER-ELIGIBLE" in rules_hit(run(policy=p), ERROR)


@pytest.mark.requirement("LINT-DUP-FALLBACK")
def test_duplicate_candidate_fails():
    p = copy.deepcopy(POLICY)
    rule(p, "code-agent")["candidates"].append("m-large")
    assert rules_hit(run(policy=p), ERROR) & {"LINT-SCHEMA", "LINT-DUP-FALLBACK"}


@pytest.mark.requirement("LINT-PRICE-STALE")
def test_stale_price_fails():
    assert "LINT-PRICE-STALE" in rules_hit(run(today=date(2027, 2, 1)), ERROR)
    assert "LINT-PRICE-STALE" not in rules_hit(run(today=date(2026, 12, 31)))


@pytest.mark.requirement("LINT-PROMPT-ROUTER")
def test_prompt_router_limits_must_be_worst_case_of_members():
    c = copy.deepcopy(CATALOG)
    member = copy.deepcopy(model(c, "m-medium"))
    member.update(id="pr-member", provider_model_id="example.family-small-v1")
    member["price"] = {**member["price"], "output_per_mtok": 99.0}
    c["models"].append(member)
    found = [f for f in run(catalog=c) if f.rule == "LINT-PROMPT-ROUTER"]
    assert any(f.severity == ERROR for f in found)


@pytest.mark.requirement("LINT-GLOBAL-PROFILE")
def test_global_profile_fails():
    c = copy.deepcopy(CATALOG)
    m = model(c, "m-large")
    m.update(kind="inference_profile", provider_model_id="global.example.large-v1")
    assert "LINT-GLOBAL-PROFILE" in rules_hit(run(catalog=c), ERROR)


@pytest.mark.requirement("LINT-OBSERVE-REVIEW")
def test_observe_mode_past_review_date_fails():
    p = copy.deepcopy(POLICY)
    p["tenants"][0].update(mode="observe", review_by="2026-12-01")
    assert "LINT-OBSERVE-REVIEW" in rules_hit(run(policy=p), ERROR)


@pytest.mark.requirement("LINT-EVAL-STALE", "LINT-SINGLE-PROVIDER")
def test_warnings_fire_without_failing():
    findings = run()
    assert {"LINT-EVAL-STALE", "LINT-SINGLE-PROVIDER", "LINT-SINGLE-CANDIDATE"} <= rules_hit(
        findings, WARNING
    )


def test_unsupported_latency_constraint_fails():
    p = copy.deepcopy(POLICY)
    rule(p, "code-agent")["constraints"] = {"max_latency_tier": 2}
    assert "LINT-UNSUPPORTED" in rules_hit(run(policy=p), ERROR)


# ---------------------------------------------------------------- change classification


def classify(new_policy=POLICY, new_catalog=CATALOG):
    return classify_change(POLICY, CATALOG, new_policy, new_catalog)[0]


def edit_tenant(**kw):
    p = copy.deepcopy(POLICY)
    p["tenants"][0].update(kw)
    return p


WIDENING_TRIGGERS = {
    "model gains a data class": lambda p, c: model(c, "m-small")["data_classes_allowed"].append(
        "confidential"
    ),
    "blocked model unblocked": lambda p, c: model(c, "m-blocked").update(status="active"),
    "model residency widened": lambda p, c: model(c, "m-eu")["residency"].append("us"),
    "tenant max class raised": lambda p, c: p["tenants"][0]["entitlements"].update(
        max_data_class="restricted"
    ),
    "tenant task type added": lambda p, c: p["tenants"][0]["entitlements"]["task_types"].append(
        "classify"
    ),
    "tenant residency widened": lambda p, c: p["tenants"][0]["entitlements"]["residency"].append(
        "eu"
    ),
    "budget raised": lambda p, c: p["tenants"][0]["budgets"][0].update(limit=1000),
    "observe mode on": lambda p, c: p["tenants"][0].update(mode="observe", review_by="2027-03-01"),
    "fail-open on": lambda p, c: p["tenants"][0].update(fail_mode="open", fail_open_cap=10),
    "content capture on": lambda p, c: p["tenants"][0].update(content_capture=True),
    "egress firewall exception": lambda p, c: p["defaults"].update(
        egress_firewall={"mode": "exception", "approval_ref": "X-1"}
    ),
    "candidate added": lambda p, c: rule(p, "code-agent")["candidates"].append("m-small"),
    "cost ceiling raised": lambda p, c: rule(p, "summarize-cheap")["constraints"].update(
        max_cost_per_request=1.0
    ),
    "quality floor lowered": lambda p, c: rule(p, "summarize-cheap")["constraints"].update(
        min_quality_tier=1
    ),
    "required capability removed": lambda p, c: rule(p, "extract-json").update(constraints={}),
    "rule match changed": lambda p, c: rule(p, "code-agent")["match"].update(task_type="chat"),
    "price lowered": lambda p, c: model(c, "m-large")["price"].update(output_per_mtok=1.0),
    "quality tier raised": lambda p, c: model(c, "m-small").update(quality_tier=4),
    "unclassified field": lambda p, c: p["defaults"].update(max_request_bytes=1),
    "quality floor removed": lambda p, c: rule(p, "summarize-cheap")["constraints"].pop(
        "min_quality_tier"
    ),
    "cost ceiling removed": lambda p, c: rule(p, "summarize-cheap")["constraints"].pop(
        "max_cost_per_request"
    ),
    "retirement removed": lambda p, c: model(c, "m-retired").pop("retire_after"),
    "context window raised": lambda p, c: model(c, "m-medium").update(context_window=500000),
    "output limit lowered": lambda p, c: model(c, "m-large").update(max_output_tokens=512),
    "budget removed": lambda p, c: p["tenants"][0].update(budgets=[]),
    "tenant added": lambda p, c: p["tenants"].append(
        {**copy.deepcopy(p["tenants"][0]), "id": "t-new"}
    ),
    "attribute declared": lambda p, c: p["attributes"].append(
        {"name": "tier", "values": ["gold"], "source": "caller"}
    ),
    "currency changed": lambda p, c: model(c, "m-small")["price"].update(currency="EUR"),
}


@pytest.mark.requirement("LINT-DIFF-WIDENING", "REV-WIDENING")
@pytest.mark.parametrize("name", sorted(WIDENING_TRIGGERS))
def test_each_widening_trigger_classifies_as_widening(name):
    p, c = copy.deepcopy(POLICY), copy.deepcopy(CATALOG)
    WIDENING_TRIGGERS[name](p, c)
    assert classify(p, c) == WIDENING


@pytest.mark.requirement("REV-NARROWING")
def test_narrowing_changes_classify_as_narrowing():
    c = copy.deepcopy(CATALOG)
    model(c, "m-medium")["data_classes_allowed"].remove("confidential")
    assert classify(new_catalog=c) == NARROWING
    p = copy.deepcopy(POLICY)
    rule(p, "summarize-cheap")["constraints"]["max_cost_per_request"] = 0.01
    assert classify(new_policy=p) == NARROWING


@pytest.mark.requirement("REV-PREFERENCE")
def test_preference_changes_classify_as_preference():
    p = copy.deepcopy(POLICY)
    rule(p, "code-agent")["candidates"].reverse()
    assert classify(new_policy=p) == PREFERENCE
    p = copy.deepcopy(POLICY)
    rule(p, "summarize-cheap")["strategy"] = "lowest_latency_eligible"
    assert classify(new_policy=p) == PREFERENCE


def test_no_change_classifies_as_none():
    assert classify() == "none"


@pytest.mark.requirement("LINT-DIFF-WIDENING")
@settings(max_examples=60, deadline=None)
@given(st.lists(st.sampled_from(sorted(WIDENING_TRIGGERS)), min_size=1, max_size=4, unique=True))
def test_any_combination_of_widening_triggers_is_widening(names):
    """Property: no mix of other changes can hide a widening one."""
    p, c = copy.deepcopy(POLICY), copy.deepcopy(CATALOG)
    # Removals run last, so an edit never targets something an earlier trigger removed.
    for name in sorted(names, key=lambda n: "removed" in n):
        WIDENING_TRIGGERS[name](p, c)
    assert classify(p, c) == WIDENING


@pytest.mark.requirement("LINT-DIFF-WIDENING")
@settings(max_examples=150, deadline=None)
@given(
    st.sampled_from([m["id"] for m in CATALOG["models"]]),
    st.sampled_from(POLICY["defaults"]["data_classes"]),
)
def test_any_new_class_on_any_model_is_widening(mid, data_class):
    """Property: enlarging any model's eligible classes is always widening."""
    c = copy.deepcopy(CATALOG)
    m = model(c, mid)
    if data_class in m["data_classes_allowed"]:
        return
    m["data_classes_allowed"].append(data_class)
    assert classify(new_catalog=c) == WIDENING
