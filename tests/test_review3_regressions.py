"""Regression tests for the independent review of batch 3 (ADR 0013).

Each test reproduces one finding with the reviewer's input and asserts the fixed behavior.
The finding number is in the test name.
"""

import copy
import json
import os
from datetime import timedelta

import pytest
from test_pipeline import (
    CATALOG_DOC,
    CLOCK,
    CODE,
    POLICY_DOC,
    FakeDispatcher,
    build,
    req,
)

from model_router.cli import main
from model_router.cost_export import export_rows
from model_router.engine import decide
from model_router.evidence import (
    GENESIS,
    ChainWriter,
    missing_outcomes,
    verify_chain,
)
from model_router.model import Catalog, ConfigError, Policy, Request, Snapshot
from model_router.pipeline import reconcile_expired
from model_router.replay import replay
from model_router.simulate import simulate
from model_router.sinks import EvidenceLog, FileSink

CATALOG = Catalog.from_dict(CATALOG_DOC)


def with_budgets(budgets, tenant=0):
    doc = copy.deepcopy(POLICY_DOC)
    doc["tenants"][tenant]["budgets"] = budgets
    return doc


def decisions(log):
    return [r for r in log.sink.records if r["record_type"] == "decision"]


@pytest.mark.requirement("P4", "BUDGET-DOWNGRADE")
def test_f1_spending_overage_never_gets_around_a_second_budget():
    doc = with_budgets([
        {"period": "day", "limit": 0.0, "on_exhaust": "downgrade",
         "downgrade_rule": "catch-all", "overage_limit": 10.0},
        {"period": "month", "limit": 1.0, "on_exhaust": "reject"},
    ])  # fmt: skip
    router, store, log = build(doc)
    results = [router.handle(req()) for _ in range(100)]
    assert any(r.status == 200 for r in results) and any(r.status == 402 for r in results)
    assert store.spent("t-app", "month", CLOCK) <= 1.0 + 1e-9
    assert store.overage_spent("t-app", "day", CLOCK) == pytest.approx(
        store.spent("t-app", "month", CLOCK)
    )
    for record in decisions(log):
        assert replay(record, doc, CATALOG_DOC).matched


def test_f2_a_hold_settled_by_the_reconciler_mid_call_is_trued_up_not_lost():
    holder = {}

    def slow(model, request):
        reconcile_expired(holder["store"], holder["log"], CLOCK + timedelta(minutes=5))
        return FakeDispatcher()(model, request)

    router, store, log = build(dispatcher=slow)
    holder.update(store=store, log=log)
    result = router.handle(req())
    assert result.status == 200
    outcomes = [r for r in log.sink.records if r["record_type"] == "outcome"]
    assert [o.get("synthesized") for o in outcomes] == [True, False]
    real = outcomes[1]["cost"]["actual"]
    assert store.spent("t-app", "month", CLOCK) == pytest.approx(real)
    rows = export_rows(decisions(log), outcomes, CATALOG)
    assert sum(r["model_cost"] + r["fallback_cost"] for r in rows) == pytest.approx(real)


def test_f3_a_failed_fsync_leaves_no_record_behind(tmp_path, monkeypatch):
    path = tmp_path / "records.jsonl"
    real_fsync, calls = os.fsync, {"n": 0}

    def flaky(fd):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(5, "EIO")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", flaky)
    router, _, _ = build(sink=FileSink(path))
    assert router.handle(req()).refusal.code == "E_EVIDENCE_UNAVAILABLE"
    assert router.handle(req()).status == 200
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert [r["sequence"] for r in records] == [0, 1]
    assert verify_chain(records) == [] and missing_outcomes(records) == []


def test_f3_a_sink_that_cannot_roll_back_refuses_every_later_write(tmp_path, monkeypatch):
    def broken(fd):
        raise OSError(5, "EIO")

    monkeypatch.setattr(os, "fsync", broken)
    sink = FileSink(tmp_path / "records.jsonl")
    router, _, _ = build(sink=sink)
    assert router.handle(req()).status == 503
    monkeypatch.undo()
    assert sink.poisoned and router.handle(req()).status == 503


@pytest.mark.requirement("REPLAY-EXACT")
def test_f4_replay_rejects_edited_attributes_mode_reservation_and_hash():
    router, _, log = build()
    router.handle(req())
    record = decisions(log)[0]
    for edit in (
        lambda r: r["attributes"]["data_class"].update(value="public"),
        lambda r: r["attributes"]["task_type"].update(value="review"),
        lambda r: r.update(mode="observe"),
        lambda r: r.update(tenant="t-restricted"),
        lambda r: r.pop("reservation"),
        lambda r: r.update(record_sha256="f" * 64),
    ):
        tampered = copy.deepcopy(record)
        edit(tampered)
        assert not replay(tampered, POLICY_DOC, CATALOG_DOC).matched


def test_f5_a_reservation_lost_to_a_race_is_recorded_and_replays():
    router, store, log = build(with_budgets([{"period": "month", "limit": 1.0,
                                              "on_exhaust": "reject"}]))  # fmt: skip
    real_snapshot = store.snapshot

    def stale(*args):
        snap = real_snapshot(*args)
        store.reserve("t-app", 0.9, "r-other", CLOCK, CLOCK + timedelta(minutes=3),
                      overage=False, first_model="m-large", decision_id="x",
                      currency="USD")  # fmt: skip
        return snap

    store.snapshot = stale
    result = router.handle(req())
    assert (result.status, result.refusal.code) == (402, "E_BUDGET")
    record = decisions(log)[0]
    assert record["reservation_conflict"] is True and "reservation" not in record
    doc = with_budgets([{"period": "month", "limit": 1.0, "on_exhaust": "reject"}])
    assert replay(record, doc, CATALOG_DOC).matched


def test_f5_a_header_given_twice_under_different_cases_is_refused():
    headers = {"x-route-task": "chat", "X-Route-Task": "code", "X-Route-Data-Class": "internal"}
    d = decide(Request("t-app", headers, 1000, 1000), Policy.from_dict(POLICY_DOC), CATALOG,
               Snapshot(clock=CLOCK, budget_remaining=100.0))  # fmt: skip
    assert (d.refusal.status, d.refusal.code) == (400, "E_BAD_HEADER")


@pytest.mark.requirement("BUDGET-DOWNGRADE")
def test_f6_a_downgrade_keeps_the_matched_rules_capability_requirements():
    doc = with_budgets([{"period": "month", "limit": 0.0, "on_exhaust": "downgrade",
                         "downgrade_rule": "summarize-cheap", "overage_limit": 5.0}])  # fmt: skip
    rule = next(r for r in doc["rules"] if r["id"] == "extract-json")
    rule.setdefault("constraints", {})["capabilities_required"] = ["json_mode"]
    router, _, log = build(doc)
    result = router.handle(req({"X-Route-Task": "extract", "X-Route-Data-Class": "internal"}))
    assert result.status == 200 and result.decision.downgraded
    assert "json_mode" in CATALOG.models[result.served_by].capabilities
    assert replay(decisions(log)[0], doc, CATALOG_DOC).matched


@pytest.mark.requirement("BUDGET-DOWNGRADE")
def test_f6_a_downgrade_that_cannot_serve_returns_the_original_budget_refusal():
    doc = with_budgets([{"period": "month", "limit": 0.0, "on_exhaust": "downgrade",
                         "downgrade_rule": "chat-fast", "overage_limit": 5.0}])  # fmt: skip
    # m-third takes only public data, so the downgrade rule cannot serve a confidential request.
    next(r for r in doc["rules"] if r["id"] == "chat-fast")["candidates"] = ["m-third"]
    router, _, log = build(doc)
    result = router.handle(req({"X-Route-Task": "code", "X-Route-Data-Class": "confidential"}))
    assert (result.status, result.refusal.code) == (402, "E_BUDGET")
    record = decisions(log)[0]
    assert record["downgraded"] is False and record["rule_id"] == "code-agent"
    assert {e["code"] for e in record["eliminated"]} == {"E_BUDGET"}


def test_f7_simulate_prices_only_the_serving_attempt_and_counts_failed_billing():
    router, _, log = build(dispatcher=FakeDispatcher({"m-large": "timeout"}, output_tokens=250))
    router.handle(req())
    all_fail, _, log2 = build(dispatcher=FakeDispatcher({"m-large": "timeout",
                                                         "m-medium": "timeout"}))  # fmt: skip
    all_fail.handle(req())
    candidate = copy.deepcopy(POLICY_DOC)
    next(r for r in candidate["rules"] if r["id"] == "code-agent")["candidates"] = ["m-medium"]
    policy = Policy.from_dict(candidate)

    outcome = next(r for r in log.sink.records if r["record_type"] == "outcome")
    report = simulate(decisions(log), {outcome["decision_id"]: outcome}, CATALOG, policy, CATALOG)
    served = next(a for a in outcome["attempts"] if a["outcome"] == "ok")
    assert report.counterfactual_low == pytest.approx(served["cost"])

    failed = next(r for r in log2.sink.records if r["record_type"] == "outcome")
    report = simulate(decisions(log2), {failed["decision_id"]: failed}, CATALOG, policy, CATALOG)
    assert report.actual_cost == pytest.approx(failed["cost"]["actual"]) and report.actual_cost > 0


@pytest.mark.requirement("CHAIN-TAMPER")
def test_f8_a_deleted_or_replaced_epoch_is_detected():
    writer = ChainWriter("task-1")
    log = EvidenceLog(writer, __import__("model_router.sinks").sinks.MemorySink())
    epochs = {}
    for epoch in (1, 2, 3):
        epochs[epoch] = [log.write({"record_type": "decision", "decision_id": f"d-{epoch}-{i}"})
                         for i in range(2)]  # fmt: skip
        if epoch < 3:
            writer.next_epoch()
    assert epochs[2][0]["prev_record_sha256"] == epochs[1][-1]["record_sha256"] != GENESIS
    intact = epochs[1] + epochs[2] + epochs[3]
    assert verify_chain(intact) == []
    assert any("epoch gap" in p.problem for p in verify_chain(epochs[1] + epochs[3]))

    forged = EvidenceLog(ChainWriter("task-1", chain_epoch=2, head=epochs[1][-1]["record_sha256"]),
                         __import__("model_router.sinks").sinks.MemorySink())  # fmt: skip
    fake = [forged.write({"record_type": "decision", "decision_id": "d-fake"})]
    assert verify_chain(epochs[1] + fake + epochs[3])
    manifest = writer.manifest("2026-12-13T12:00:00Z")
    assert any("no manifest" in p.problem for p in verify_chain(intact, [manifest]))


def test_f10_attested_attributes_and_their_attesters_are_recorded():
    doc = copy.deepcopy(POLICY_DOC)
    doc["attributes"] = [{"name": "complexity", "values": ["low", "high"], "source": "attested",
                          "attesters": ["classifier-svc"]}]  # fmt: skip
    router, _, log = build(doc)
    request = Request("t-app", {**CODE, "X-Route-Attr-complexity": "high"}, 1000, 1000,
                      attester="classifier-svc")  # fmt: skip
    assert router.handle(request).status == 200
    record = decisions(log)[0]
    assert record["attributes"]["complexity"] == {
        "value": "high", "provenance": "attested", "attester": "classifier-svc"}  # fmt: skip
    assert replay(record, doc, CATALOG_DOC).matched


def test_f11_an_outcome_without_its_decision_is_exported_unattributed():
    router, _, log = build()
    router.handle(req())
    outcomes = [r for r in log.sink.records if r["record_type"] == "outcome"]
    rows = export_rows([], outcomes, CATALOG)
    assert [r["tenant"] for r in rows] == ["unattributed"]
    assert sum(r["model_cost"] for r in rows) == pytest.approx(outcomes[0]["cost"]["actual"])


def test_f12_a_catalog_in_two_currencies_does_not_load():
    doc = copy.deepcopy(CATALOG_DOC)
    next(m for m in doc["models"] if m["id"] == "m-medium")["price"]["currency"] = "EUR"
    with pytest.raises(ConfigError, match="currencies"):
        Catalog.from_dict(doc)


def test_f13_a_tenant_with_no_budget_records_valid_json():
    doc = with_budgets([])
    router, _, log = build(doc)
    assert router.handle(req()).status == 200
    record = decisions(log)[0]
    json.loads(json.dumps(record, allow_nan=False))
    assert record["state_snapshot"]["budget_remaining"] is None
    assert replay(record, doc, CATALOG_DOC).matched


def test_f14_verify_reports_a_malformed_record_instead_of_crashing(tmp_path, capsys):
    path = tmp_path / "bad.jsonl"
    path.write_text('{"record_type": "decision"}\n')
    assert main(["verify", str(path)]) == 1
    assert "malformed record" in capsys.readouterr().out
