"""Batch 1 acceptance: golden fixtures are well formed and cover the decision space.

These tests check the fixtures themselves, not an engine. The engine arrives in
batch 2, and tests/test_engine_golden.py will then run every fixture through it.
Structural checks here catch a fixture that could never pass: an unknown model,
a requirement ID that does not exist, a refusal with a ranked list, and so on.
"""

import json
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "tests" / "golden"

FILTER_CODES = [
    "E_STATUS",
    "E_DATA_CLASS",
    "E_RESIDENCY",
    "E_CAPABILITY",
    "E_CONTEXT",
    "E_COST_CEILING",
    "E_QUALITY_FLOOR",
    "E_CIRCUIT_OPEN",
    "E_BUDGET",
]
REFUSAL_CODES = {
    400: {"E_ENTITLEMENT", "E_UNDECLARED_ATTRIBUTE", "E_BAD_HEADER"},
    402: {"E_BUDGET"},
    422: {"E_NO_ELIGIBLE"},
    503: {"E_ALL_UNAVAILABLE", "E_EVIDENCE_UNAVAILABLE"},
}
STRATEGIES = {
    "ordered",
    "cheapest_eligible",
    "lowest_latency_eligible",
    "highest_quality_within_cost",
}


class _NoDates(yaml.SafeLoader):
    pass


_NoDates.yaml_implicit_resolvers = {
    k: [(t, r) for t, r in v if t != "tag:yaml.org,2002:timestamp"]
    for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def load(path: Path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_NoDates)


FIXTURES_DOC = load(GOLDEN / "fixtures.yaml")
FIXTURES = FIXTURES_DOC["fixtures"]
CATALOG = {m["id"]: m for m in load(GOLDEN / "catalog.yaml")["models"]}
POLICY = load(GOLDEN / "policy.yaml")
RULES = {r["id"]: r for r in POLICY["rules"]}
TENANTS = {t["id"]: t for t in POLICY["tenants"]}
REGISTER = {r["id"] for r in load(ROOT / "requirements" / "register.yaml")["requirements"]}


def ids(fx):
    return fx["id"]


def test_fixture_file_matches_schema():
    schema = json.loads((GOLDEN / "fixture.schema.json").read_text())
    errs = sorted(e.message for e in Draft202012Validator(schema).iter_errors(FIXTURES_DOC))
    assert errs == []


def test_fixture_ids_are_unique():
    seen = [f["id"] for f in FIXTURES]
    assert len(seen) == len(set(seen))


@pytest.mark.parametrize("fx", FIXTURES, ids=ids)
def test_fixture_references_resolve(fx):
    assert fx["request"]["tenant"] in TENANTS
    exp = fx["expect"]
    if exp["rule_id"] is not None:
        rule = RULES[exp["rule_id"]]
        named = {e["model"] for e in exp["eliminated"]} | set(exp["ranked"])
        assert named <= set(rule["candidates"]), "fixture names a model the rule does not list"
        assert named == set(rule["candidates"]), "every candidate must be eliminated or ranked"
    for e in exp["eliminated"]:
        assert e["code"] in FILTER_CODES
    state = {**FIXTURES_DOC["defaults"]["state"], **fx.get("state", {})}
    for m in state["breakers_open"]:
        assert m in CATALOG
    if state["session_pin"]:
        assert state["session_pin"]["model"] in CATALOG


@pytest.mark.parametrize("fx", FIXTURES, ids=ids)
def test_requirement_ids_exist_in_register(fx):
    missing = [r for r in fx["requirements"] if r not in REGISTER]
    assert missing == []


@pytest.mark.parametrize("fx", FIXTURES, ids=ids)
def test_refusals_are_internally_consistent(fx):
    exp = fx["expect"]
    if exp["refusal"] is None:
        assert exp["ranked"], "a dispatch must rank at least one model"
        assert exp["hold"] is not None and exp["hold"] > 0
        return
    status, code = exp["refusal"]["status"], exp["refusal"]["code"]
    assert code in REFUSAL_CODES[status]
    assert exp["hold"] is None
    if status == 400:
        assert exp["rule_id"] is None and exp["eliminated"] == [] and exp["ranked"] == []
    if status in (422, 503) or (status == 402 and exp["ranked"] == []):
        assert exp["ranked"] == []


@pytest.mark.parametrize("fx", FIXTURES, ids=ids)
def test_eliminations_follow_candidate_order(fx):
    exp = fx["expect"]
    if exp["rule_id"] is None:
        return
    order = RULES[exp["rule_id"]]["candidates"]
    listed = [e["model"] for e in exp["eliminated"]]
    assert listed == [m for m in order if m in listed]


def test_every_filter_code_is_exercised():
    used = {e["code"] for f in FIXTURES for e in f["expect"]["eliminated"]}
    assert set(FILTER_CODES) <= used


def test_every_strategy_is_exercised():
    used = {RULES[f["expect"]["rule_id"]]["strategy"] for f in FIXTURES if f["expect"]["rule_id"]}
    assert used == STRATEGIES


def test_every_pin_and_hint_state_is_exercised():
    pins = {f["expect"].get("pin", "none") for f in FIXTURES}
    hints = {f["expect"].get("hint", "none") for f in FIXTURES}
    assert pins == {"none", "honored", "broken", "expired"}
    assert hints == {
        "none",
        "applied",
        "eliminated",
        "ignored_unknown",
        "ignored_strategy",
        "overridden_by_pin",
    }


def test_every_refusal_status_the_engine_decides_is_exercised():
    statuses = {f["expect"]["refusal"]["status"] for f in FIXTURES if f["expect"]["refusal"]}
    assert statuses == {400, 402, 422, 503}


def test_hand_computed_hold_matches_conventions():
    """Recompute each dispatch hold from the catalog using ADR 0010's cost conventions.

    This is a check on the arithmetic in fixtures.yaml, not an engine: it reads the
    expected ranked list from the fixture instead of deciding it.
    """
    cap = POLICY["defaults"]["max_output_tokens"]
    for fx in FIXTURES:
        exp = fx["expect"]
        if exp["refusal"] is not None:
            continue
        req = fx["request"]
        out_req = min(req.get("max_tokens", cap), cap)
        rule = RULES[exp["rule_id"]]
        attempts = rule.get("fallback", POLICY["defaults"]["fallback"])["max_attempts"]

        def worst(model_id, out_req=out_req, req=req):
            m = CATALOG[model_id]
            out = min(out_req, m["max_output_tokens"])
            p = m["price"]
            return (
                req["estimated_input_tokens"] * p["input_per_mtok"] + out * p["output_per_mtok"]
            ) / 1e6

        expected = max(worst(m) for m in exp["ranked"]) * attempts
        assert exp["hold"] == pytest.approx(expected, abs=1e-9), fx["id"]


def test_engine_reproduces_every_fixture():
    pytest.importorskip("model_router.engine", reason="the engine arrives in batch 2")
