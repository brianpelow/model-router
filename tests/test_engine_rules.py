"""Targeted engine tests for paths the golden fixtures leave open.

ADR 0010 listed the fixture gaps batch 2 should close. Each test here starts from
the golden configuration and changes the least it can to reach one path.
"""

import copy

import pytest
from conftest import GOLDEN, load_yaml

from model_router.engine import decide
from model_router.model import (
    Catalog,
    ConfigError,
    Policy,
    Request,
    SessionPin,
    Snapshot,
    parse_instant,
)

CLOCK = parse_instant("2026-12-13T12:00:00Z")
POLICY_DOC = load_yaml(GOLDEN / "policy.yaml")
CATALOG_DOC = load_yaml(GOLDEN / "catalog.yaml")


def build(policy_edit=None, catalog_edit=None):
    p, c = copy.deepcopy(POLICY_DOC), copy.deepcopy(CATALOG_DOC)
    if policy_edit:
        policy_edit(p)
    if catalog_edit:
        catalog_edit(c)
    return Policy.from_dict(p), Catalog.from_dict(c)


def snap(budget=50.0, breakers=(), pin=None):
    return Snapshot(CLOCK, budget, frozenset(breakers), pin)


def req(tenant="t-app", max_tokens=1000, tokens=1000, attester=None, hint=None, **headers):
    h = dict(headers)
    return Request(tenant, h, tokens, max_tokens, hint, attester)


def model_doc(c, mid):
    return next(m for m in c["models"] if m["id"] == mid)


def refusal(d):
    return (d.refusal.status, d.refusal.code) if d.refusal else None


POLICY, CATALOG = build()


@pytest.mark.requirement("ALG-01", "ERR-400")
def test_unknown_tenant_is_refused():
    d = decide(req(tenant="t-nobody", **{"X-Route-Task": "chat"}), POLICY, CATALOG, snap())
    assert refusal(d) == (400, "E_ENTITLEMENT")


@pytest.mark.requirement("ALG-02", "ERR-400")
def test_unknown_routing_header_and_bad_values_are_refused():
    base = {"X-Route-Task": "summarize", "X-Route-Data-Class": "internal"}
    bad_header = req(**base, **{"X-Route-Priority": "high"})
    assert refusal(decide(bad_header, POLICY, CATALOG, snap())) == (400, "E_BAD_HEADER")
    bad_class = req(**{"X-Route-Task": "summarize", "X-Route-Data-Class": "secret"})
    assert refusal(decide(bad_class, POLICY, CATALOG, snap())) == (400, "E_BAD_HEADER")
    bad_value = req(**base, **{"X-Route-Attr-complexity": "medium"})
    assert refusal(decide(bad_value, POLICY, CATALOG, snap())) == (400, "E_BAD_HEADER")


@pytest.mark.requirement("ALG-02", "ATTR-DEFAULT-CLASS")
def test_missing_task_defaults_to_chat():
    d = decide(req(**{"X-Route-Data-Class": "public"}), POLICY, CATALOG, snap())
    assert d.attributes["task_type"] == ("chat", "defaulted")
    assert d.rule_id == "chat-fast"


@pytest.mark.requirement("ATTR-ATTESTED", "THR-ATTR-STEER")
def test_attested_attribute_from_an_attester_routes_and_others_are_refused():
    def add_rule(p):
        p["rules"].insert(
            0,
            {"id": "complex-summaries", "match": {"attributes": {"complexity": "high"}},
             "candidates": ["m-large"], "strategy": "ordered"},
        )  # fmt: skip

    policy, catalog = build(policy_edit=add_rule)
    headers = {"X-Route-Task": "summarize", "X-Route-Data-Class": "internal",
               "X-Route-Attr-complexity": "high"}  # fmt: skip
    ok = decide(req(attester="classifier-svc", **headers), policy, catalog, snap())
    assert ok.rule_id == "complex-summaries" and ok.ranked == ("m-large",)
    denied = decide(req(attester="someone-else", **headers), policy, catalog, snap())
    assert refusal(denied) == (400, "E_ENTITLEMENT")


@pytest.mark.requirement("THR-ATTR-STEER")
def test_custom_attributes_cannot_set_data_class():
    """A policy cannot declare an attribute named after a built-in one (ADR 0013, item 6),
    so a caller can never reach data_class through X-Route-Attr-."""

    def declare(p):
        p["attributes"].append({"name": "data_class", "values": ["public"], "source": "caller"})

    with pytest.raises(ConfigError, match="reserved"):
        build(policy_edit=declare)


@pytest.mark.requirement("ALG-03", "COST-WORST-CASE")
def test_model_output_limit_below_the_request_bounds_worst_case():
    policy, catalog = build(catalog_edit=lambda c: model_doc(c, "m-small").update(
        max_output_tokens=1000))  # fmt: skip
    d = decide(
        req(max_tokens=4096, **{"X-Route-Task": "summarize", "X-Route-Data-Class": "internal"}),
        policy,
        catalog,
        snap(),
    )
    assert d.worst_case["m-small"] == pytest.approx((1000 * 0.25 + 1000 * 1.25) / 1e6)
    assert d.worst_case["m-medium"] == pytest.approx((1000 * 3 + 4096 * 15) / 1e6)


@pytest.mark.requirement("ALG-05", "PIN-FIRST")
def test_pin_is_placed_first_even_when_the_strategy_ranks_it_last():
    pin = SessionPin("m-medium", CLOCK)
    d = decide(
        req(**{"X-Route-Task": "review", "X-Route-Data-Class": "internal",
               "X-Route-Session": "s"}),
        POLICY, CATALOG, snap(pin=pin),
    )  # fmt: skip
    assert d.ranked == ("m-medium", "m-large")


def test_deprecated_model_stays_eligible_and_retire_date_is_inclusive():
    def edit(c):
        model_doc(c, "m-small").update(status="deprecated")
        model_doc(c, "m-retired").update(retire_after="2026-12-13")

    policy, catalog = build(catalog_edit=edit)
    d = decide(
        req(max_tokens=500, tokens=500, **{"X-Route-Task": "chat", "X-Route-Data-Class": "public"}),
        policy,
        catalog,
        snap(),
    )
    assert "m-small" in d.ranked and "m-retired" in d.ranked


@pytest.mark.requirement("BOUNDARY-INCLUSIVE")
def test_limits_are_inclusive():
    exact = (1000 * 0.25 + 1000 * 1.25) / 1e6  # m-small worst case
    policy, catalog = build(policy_edit=lambda p: next(
        r for r in p["rules"] if r["id"] == "summarize-cheap")["constraints"].update(
        max_cost_per_request=exact))  # fmt: skip
    headers = {"X-Route-Task": "summarize", "X-Route-Data-Class": "internal"}
    d = decide(req(**headers), policy, catalog, snap(budget=exact * 2))
    assert d.ranked == ("m-small",)
    assert d.hold == pytest.approx(exact * 2)
    tight = decide(req(**headers), policy, catalog, snap(budget=exact * 2 - 1e-9))
    assert refusal(tight) == (402, "E_BUDGET")


def test_rule_matching_on_data_class_tenant_and_token_range():
    def edit(p):
        p["rules"][:0] = [
            {"id": "big-input", "match": {"token_estimate": {"min": 100000}},
             "candidates": ["m-large"], "strategy": "ordered"},
            {"id": "restricted-tenant", "match": {"tenant": "t-restricted",
             "data_class": "restricted"}, "candidates": ["m-large"], "strategy": "ordered"},
        ]  # fmt: skip

    policy, catalog = build(policy_edit=edit)
    big = decide(req(tokens=150000, max_tokens=100, **{"X-Route-Task": "chat",
                 "X-Route-Data-Class": "public"}), policy, catalog, snap())  # fmt: skip
    assert big.rule_id == "big-input"
    restricted = decide(req(tenant="t-restricted", **{"X-Route-Task": "chat",
                        "X-Route-Data-Class": "restricted"}), policy, catalog, snap())  # fmt: skip
    assert restricted.rule_id == "restricted-tenant"
    other = decide(req(tenant="t-restricted", **{"X-Route-Task": "chat",
                   "X-Route-Data-Class": "internal"}), policy, catalog, snap())  # fmt: skip
    assert other.rule_id == "chat-fast"


def test_cost_and_quality_ties_break_on_id():
    def edit(c):
        twin = copy.deepcopy(model_doc(c, "m-medium"))
        twin["id"] = "m-medium-b"
        c["models"].append(twin)

    def add(p):
        for r in p["rules"]:
            if r["id"] in ("summarize-cheap", "review-quality"):
                r["candidates"].insert(0, "m-medium-b")

    policy, catalog = build(policy_edit=add, catalog_edit=edit)
    cheap = decide(req(**{"X-Route-Task": "summarize", "X-Route-Data-Class": "internal"}),
                   policy, catalog, snap())  # fmt: skip
    assert cheap.ranked[1:3] == ("m-medium", "m-medium-b")
    quality = decide(req(**{"X-Route-Task": "review", "X-Route-Data-Class": "internal"}),
                     policy, catalog, snap())  # fmt: skip
    assert quality.ranked == ("m-large", "m-medium", "m-medium-b")
