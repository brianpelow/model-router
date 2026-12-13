"""Batch 2 acceptance: the engine reproduces every golden fixture.

The fixtures were written before the engine existed. If one fails, the engine
is wrong or the framework is ambiguous. Fixtures are never edited to match
engine output (AGENTS.md).
"""

import pytest
from conftest import GOLDEN, fixture_inputs, load_yaml

from model_router.engine import decide, pin_after

DOC = load_yaml(GOLDEN / "fixtures.yaml")
DEFAULT_STATE = DOC["defaults"]["state"]
FIXTURES = DOC["fixtures"]


@pytest.mark.parametrize("fx", FIXTURES, ids=lambda f: f["id"])
def test_engine_reproduces_fixture(fx, policy, catalog):
    request, snapshot = fixture_inputs(fx, DEFAULT_STATE)
    decision = decide(request, policy, catalog, snapshot)
    exp = fx["expect"]

    assert decision.rule_id == exp["rule_id"]
    assert [(e.model, e.code) for e in decision.eliminated] == [
        (e["model"], e["code"]) for e in exp["eliminated"]
    ]
    assert list(decision.ranked) == exp["ranked"]
    assert decision.pin == exp.get("pin", "none")
    assert decision.hint == exp.get("hint", "none")
    assert decision.affinity_broken == exp.get("affinity_broken", False)
    assert decision.delegated_selection == exp.get("delegated_selection", False)

    for name, want in (exp.get("attributes") or {}).items():
        value, provenance = decision.attributes[name]
        assert (value, provenance) == (want["value"], want["provenance"]), name

    if exp["refusal"] is None:
        assert decision.refusal is None
        assert decision.hold == pytest.approx(exp["hold"], abs=1e-9)
    else:
        assert decision.refusal is not None
        assert (decision.refusal.status, decision.refusal.code) == (
            exp["refusal"]["status"],
            exp["refusal"]["code"],
        )
        assert decision.hold is None

    outcome = fx.get("simulated_outcome")
    if outcome:
        served = next(a["model"] for a in outcome["attempts"] if a["outcome"] == "ok")
        rule = next(r for r in policy.rules if r.id == decision.rule_id)
        assert pin_after(decision, served, rule.affinity) == outcome["expect_pin_after"]
