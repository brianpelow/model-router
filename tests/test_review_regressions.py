"""Regression tests for the batch 2 independent review (ADR 0011, items 9 to 14).

Each test reproduces a finding with the reviewer's own input and asserts the fix.
"""

import copy
import json
import os
import subprocess
import sys
from datetime import date

import pytest
from conftest import GOLDEN, ROOT, load_yaml

from model_router.cli import load_schema
from model_router.engine import decide
from model_router.lint import NARROWING, WIDENING, classify_change, lint
from model_router.model import Catalog, Policy, Request, SessionPin, Snapshot, parse_instant

POLICY = load_yaml(GOLDEN / "policy.yaml")
CATALOG = load_yaml(GOLDEN / "catalog.yaml")
CLOCK = parse_instant("2026-12-13T12:00:00Z")


def classify(p, c=CATALOG):
    return classify_change(POLICY, CATALOG, p, c)[0]


def rule(doc, rid):
    return next(r for r in doc["rules"] if r["id"] == rid)


def model(doc, mid):
    return next(m for m in doc["models"] if m["id"] == mid)


def engine(p=POLICY, c=CATALOG):
    return Policy.from_dict(p), Catalog.from_dict(c)


def snap(**kw):
    return Snapshot(clock=kw.pop("clock", CLOCK), budget_remaining=kw.pop("budget", 50.0), **kw)


def run_lint(p=POLICY, c=CATALOG):
    return lint(p, c, date(2026, 12, 13), load_schema("policy.schema.json"),
                load_schema("catalog.schema.json"))  # fmt: skip


# ---------------------------------------------------------------- classification


@pytest.mark.requirement("LINT-DIFF-WIDENING", "REV-WIDENING")
def test_c1_removing_a_quality_floor_or_ceiling_is_widening():
    p = copy.deepcopy(POLICY)
    del rule(p, "summarize-cheap")["constraints"]["min_quality_tier"]
    assert classify(p) == WIDENING
    p = copy.deepcopy(POLICY)
    del rule(p, "summarize-cheap")["constraints"]["max_cost_per_request"]
    assert classify(p) == WIDENING


@pytest.mark.requirement("LINT-DIFF-WIDENING")
def test_c2_setting_a_class_ceiling_above_the_default_is_widening():
    old = copy.deepcopy(POLICY)
    old["defaults"]["default_data_class"] = "public"
    del old["tenants"][0]["entitlements"]["max_data_class"]
    new = copy.deepcopy(old)
    new["tenants"][0]["entitlements"]["max_data_class"] = "restricted"
    assert classify_change(old, CATALOG, new, CATALOG)[0] == WIDENING


@pytest.mark.requirement("LINT-DIFF-WIDENING")
@pytest.mark.parametrize(
    "edit",
    [
        lambda p, c: p["tenants"][0]["budgets"][0].update(
            on_exhaust="downgrade", downgrade_rule="catch-all", overage_limit=10
        ),
        lambda p, c: model(c, "m-small")["price"].update(currency="EUR"),
        lambda p, c: model(c, "m-small")["price"].update(
            long_context_bands=[
                {"above_input_tokens": 1, "input_per_mtok": 0.0, "output_per_mtok": 0.0}
            ]
        ),  # fmt: skip
        lambda p, c: p["tenants"][0].update(mode="observe", review_by="2027-01-01"),
    ],
    ids=["downgrade enabled", "currency", "long-context bands", "observe on"],
)
def test_m1_other_widenings_classify_as_widening(edit):
    p, c = copy.deepcopy(POLICY), copy.deepcopy(CATALOG)
    edit(p, c)
    assert classify(p, c) == WIDENING


@pytest.mark.requirement("LINT-DIFF-WIDENING")
def test_m1_raising_overage_or_extending_observe_review_is_widening():
    base = copy.deepcopy(POLICY)
    base["tenants"][0]["budgets"][0].update(
        on_exhaust="downgrade", downgrade_rule="catch-all", overage_limit=10
    )
    base["tenants"][0].update(mode="observe", review_by="2027-01-01")
    raised = copy.deepcopy(base)
    raised["tenants"][0]["budgets"][0]["overage_limit"] = 1000
    assert classify_change(base, CATALOG, raised, CATALOG)[0] == WIDENING
    extended = copy.deepcopy(base)
    extended["tenants"][0]["review_by"] = "2027-06-01"
    assert classify_change(base, CATALOG, extended, CATALOG)[0] == WIDENING


def test_m1_price_source_change_is_at_least_preference():
    c = copy.deepcopy(CATALOG)
    model(c, "m-small")["price"]["source"] = "new pricing page"
    assert classify(POLICY, c) != "none"


@pytest.mark.requirement("LINT-DIFF-WIDENING")
def test_m8_change_order_does_not_depend_on_the_hash_seed():
    script = (
        "import json,sys; sys.path.insert(0,'tests');"
        "from conftest import GOLDEN, load_yaml;"
        "from model_router.lint import classify_change;"
        "p=load_yaml(GOLDEN/'policy.yaml'); c=load_yaml(GOLDEN/'catalog.yaml');"
        "import copy; n=copy.deepcopy(p);"
        "n['tenants'][0]['budgets']=[{'period':'month','limit':900,'on_exhaust':'reject'},"
        "{'period':'day','limit':50,'on_exhaust':'reject'}];"
        "p['tenants'][0]['budgets'].append({'period':'day','limit':5,'on_exhaust':'reject'});"
        "print(json.dumps([(x.kind,x.where,x.what) for x in classify_change(p,c,n,c)[1]]))"
    )
    outputs = set()
    for seed in ("0", "1", "2", "3", "42", "1234"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        out = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=env,
                             capture_output=True, text=True, check=True)  # fmt: skip
        outputs.add(out.stdout)
    assert len(outputs) == 1


# ---------------------------------------------------------------- engine


@pytest.mark.requirement("COST-WORST-CASE")
def test_m2_long_context_bands_raise_worst_case_cost():
    c = copy.deepcopy(CATALOG)
    model(c, "m-large")["price"]["long_context_bands"] = [
        {"above_input_tokens": 100000, "input_per_mtok": 30.0, "output_per_mtok": 150.0}
    ]
    policy, catalog = engine(c=c)
    headers = {"X-Route-Task": "extract", "X-Route-Data-Class": "internal"}
    big = decide(Request("t-app", headers, 125000, 4096), policy, catalog, snap())
    assert big.worst_case["m-large"] == pytest.approx((125000 * 30 + 4096 * 150) / 1e6)
    small = decide(Request("t-app", headers, 1000, 1000), policy, catalog, snap())
    assert small.worst_case["m-large"] == pytest.approx((1000 * 15 + 1000 * 75) / 1e6)


@pytest.mark.requirement("ALG-02", "ERR-400")
def test_m4_header_values_are_checked_before_entitlement_and_in_sorted_order():
    policy, catalog = engine()
    bad_class = Request("t-app", {"X-Route-Task": "classify", "X-Route-Data-Class": "secret"}, 1)
    assert decide(bad_class, policy, catalog, snap()).refusal.code == "E_BAD_HEADER"
    mixed = Request("t-app", {"X-Route-Attr-foo": "x", "X-Route-Bogus": "y"}, 1)
    assert decide(mixed, policy, catalog, snap()).refusal.code == "E_BAD_HEADER"
    reordered = Request("t-app", {"X-Route-Bogus": "y", "X-Route-Attr-foo": "x"}, 1)
    assert decide(reordered, policy, catalog, snap()).refusal.code == "E_BAD_HEADER"


@pytest.mark.requirement("P1")
def test_m5_retirement_uses_the_utc_date_whatever_the_offset():
    policy, catalog = engine()
    headers = {"X-Route-Task": "chat", "X-Route-Data-Class": "public"}
    req = Request("t-app", headers, 500, 500)
    utc = decide(req, policy, catalog, snap(clock=parse_instant("2026-07-01T02:00:00Z")))
    offset = decide(req, policy, catalog, snap(clock=parse_instant("2026-06-30T22:00:00-04:00")))
    assert utc == offset
    assert ("m-retired", "E_STATUS") in [(e.model, e.code) for e in utc.eliminated]


@pytest.mark.requirement("THR-KILL-SWITCH")
def test_kill_switch_blocks_models_and_disables_tenants():
    policy, catalog = engine()
    headers = {"X-Route-Task": "code", "X-Route-Data-Class": "internal"}
    d = decide(Request("t-app", headers, 1000, 1000), policy, catalog,
               snap(blocked_models=frozenset({"m-large"})))  # fmt: skip
    assert ("m-large", "E_STATUS") in [(e.model, e.code) for e in d.eliminated]
    assert d.ranked == ("m-medium",)
    off = decide(Request("t-app", headers, 1000, 1000), policy, catalog,
                 snap(disabled_tenants=frozenset({"t-app"})))  # fmt: skip
    assert (off.refusal.status, off.refusal.code) == (400, "E_ENTITLEMENT")


def test_route_headers_are_case_insensitive():
    policy, catalog = engine()
    lower = Request("t-app", {"x-route-task": "code", "x-route-data-class": "internal"}, 1000, 1000)
    d = decide(lower, policy, catalog, snap())
    assert d.rule_id == "code-agent"
    assert d.attributes["data_class"] == ("internal", "supplied")
    undeclared = Request("t-app", {"x-route-attr-foo": "x"}, 1000)
    assert decide(undeclared, policy, catalog, snap()).refusal.code == "E_UNDECLARED_ATTRIBUTE"


@pytest.mark.requirement("HINT-APPLIED", "PIN-OVER-HINT")
def test_hint_equal_to_honored_pin_is_applied_under_any_strategy():
    policy, catalog = engine()
    headers = {
        "X-Route-Task": "summarize",
        "X-Route-Data-Class": "internal",
        "X-Route-Session": "s",
    }
    d = decide(Request("t-app", headers, 1000, 1000, model_hint="m-medium"), policy, catalog,
               snap(session_pin=SessionPin("m-medium", CLOCK)))  # fmt: skip
    assert d.pin == "honored" and d.hint == "applied"
    assert d.ranked[0] == "m-medium"


def test_decision_records_the_tenant_mode():
    p = copy.deepcopy(POLICY)
    p["tenants"][0].update(mode="observe", review_by="2027-01-01")
    policy, catalog = engine(p)
    d = decide(Request("t-app", {"X-Route-Task": "code"}, 1000, 1000), policy, catalog, snap())
    assert d.mode == "observe"


# ---------------------------------------------------------------- lint


@pytest.mark.requirement("LINT-NEVER-ELIGIBLE")
def test_m6_never_eligible_considers_capabilities_and_residency():
    p = copy.deepcopy(POLICY)
    r = rule(p, "code-agent")
    r["candidates"] = ["m-medium", "m-small"]
    r["constraints"] = {"capabilities_required": ["vision"]}
    assert any(f.rule == "LINT-NEVER-ELIGIBLE" for f in run_lint(p))
    p = copy.deepcopy(POLICY)
    r = rule(p, "code-agent")
    r["match"]["data_class"] = "internal"
    r["candidates"] = ["m-eu", "m-third"]
    assert any(f.rule == "LINT-NEVER-ELIGIBLE" for f in run_lint(p))


@pytest.mark.requirement("LINT-SHADOWED")
def test_m6_an_open_token_range_shadows_later_rules():
    p = copy.deepcopy(POLICY)
    p["rules"].insert(0, {"id": "any-size", "match": {"token_estimate": {"min": 0}},
                          "candidates": ["m-large"], "strategy": "ordered"})  # fmt: skip
    shadowed = {f.where for f in run_lint(p) if f.rule == "LINT-SHADOWED"}
    assert "rule code-agent" in shadowed and "rule catch-all" in shadowed


@pytest.mark.requirement("LINT-PROMPT-ROUTER")
def test_m6_prompt_router_must_cover_member_output_and_residency():
    c = copy.deepcopy(CATALOG)
    member = copy.deepcopy(model(c, "m-small"))
    member.update(id="pr-member", provider_model_id="example.family-small-v1",
                  max_output_tokens=16000)  # fmt: skip
    c["models"].append(member)
    found = [f for f in run_lint(c=c) if f.rule == "LINT-PROMPT-ROUTER"]
    assert any(f.severity == "error" for f in found)


@pytest.mark.requirement("LINT-DUP-FALLBACK")
def test_duplicate_candidates_are_rejected_by_schema_uniqueness():
    p = copy.deepcopy(POLICY)
    rule(p, "code-agent")["candidates"].append("m-large")
    found = [f for f in run_lint(p) if f.rule == "LINT-SCHEMA"]
    assert any("non-unique" in f.message for f in found)


def test_narrowing_still_classifies_as_narrowing_after_the_fix():
    p = copy.deepcopy(POLICY)
    rule(p, "code-agent")["constraints"] = {"min_quality_tier": 3}
    assert classify(p) == NARROWING


def test_determinism_of_decide_across_hash_seeds():
    script = (
        "import json,sys; sys.path.insert(0,'tests');"
        "from conftest import GOLDEN, load_yaml, golden_policy, golden_catalog, fixture_inputs;"
        "from model_router.engine import decide;"
        "doc=load_yaml(GOLDEN/'fixtures.yaml'); p=golden_policy(); c=golden_catalog(); out=[];"
        "[out.append(repr(decide(*fixture_inputs(f, doc['defaults']['state'])[:1], p, c,"
        " fixture_inputs(f, doc['defaults']['state'])[1]))) for f in doc['fixtures']];"
        "print(json.dumps(out))"
    )
    outputs = set()
    for seed in ("0", "7", "99"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        res = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=env,
                             capture_output=True, text=True, check=True)  # fmt: skip
        outputs.add(res.stdout)
    assert len(outputs) == 1
    assert json.loads(outputs.pop())
