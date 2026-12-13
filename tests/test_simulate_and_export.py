"""Batch 3 acceptance: simulate, --block-provider and the cost export, on records the
real pipeline produced. The CLI is exercised end to end on the same records file.
"""

import copy
import itertools
import json

import pytest
from conftest import GOLDEN, load_yaml
from jsonschema import Draft202012Validator, FormatChecker

from model_router.cli import load_schema, main
from model_router.cost_export import export_rows
from model_router.evidence import Attempt, ChainWriter, ConfigRef, doc_hash
from model_router.model import Catalog, Policy, Request, parse_instant
from model_router.pipeline import Router
from model_router.simulate import TokenFactors, block_provider, simulate
from model_router.sinks import EvidenceLog, FileSink
from model_router.state import InMemoryStateStore

POLICY_DOC = load_yaml(GOLDEN / "policy.yaml")
CATALOG_DOC = load_yaml(GOLDEN / "catalog.yaml")
CLOCK = parse_instant("2026-12-13T12:00:00Z")
TRAFFIC = [
    ("t-app", {"X-Route-Task": "code", "X-Route-Data-Class": "internal"}),
    ("t-app", {"X-Route-Task": "chat", "X-Route-Data-Class": "public"}),
    ("t-app", {"X-Route-Task": "summarize", "X-Route-Data-Class": "internal"}),
    ("t-app", {"X-Route-Task": "review", "X-Route-Data-Class": "internal"}),
    ("t-restricted", {"X-Route-Task": "classify", "X-Route-Data-Class": "internal"}),
]


def dispatcher(model, request):
    outcome = "throttled" if model.id == "m-large" else "ok"
    out = 300 if outcome == "ok" else 0
    tokens = request.estimated_input_tokens if outcome == "ok" else 0
    reported = model.members[0] if model.members else model.provider_model_id
    return Attempt(model.id, outcome, 50, tokens, out, provider_reported_model=reported)


@pytest.fixture(scope="module")
def records_file(tmp_path_factory):
    path = tmp_path_factory.mktemp("evidence") / "records.jsonl"
    policy, catalog = Policy.from_dict(POLICY_DOC), Catalog.from_dict(CATALOG_DOC)
    ids = (f"00000000-0000-4000-8000-{n:012d}" for n in itertools.count())
    router = Router(
        policy,
        catalog,
        ConfigRef(doc_hash(POLICY_DOC), doc_hash(CATALOG_DOC), "c" * 40),
        InMemoryStateStore(policy),
        EvidenceLog(ChainWriter("task-1"), FileSink(path)),
        dispatcher,
        clock=lambda: CLOCK,
        new_id=lambda: next(ids),
        trace_ids=lambda: ("3" * 32, "4" * 16),
    )
    for tenant, headers in TRAFFIC * 4:
        router.handle(Request(tenant, dict(headers), 1000, 1000))
    return path


def split(path):
    records = [json.loads(line) for line in path.read_text().splitlines()]
    decisions = [r for r in records if r["record_type"] == "decision"]
    outcomes = {r["decision_id"]: r for r in records if r["record_type"] == "outcome"}
    return decisions, outcomes


def test_simulating_the_same_configuration_changes_nothing(records_file):
    decisions, outcomes = split(records_file)
    catalog = Catalog.from_dict(CATALOG_DOC)
    report = simulate(decisions, outcomes, catalog, Policy.from_dict(POLICY_DOC), catalog)
    assert report.requests == 20 and report.changed == [] and report.newly_refused == []
    assert report.counterfactual_low == pytest.approx(report.actual_cost)
    assert report.counterfactual_high == pytest.approx(report.actual_cost)
    assert "outside what the router can measure" in report.caveat


@pytest.mark.requirement("SIM-BLOCK-PROVIDER")
def test_block_provider_reports_unservable_requests_and_the_cost_change(records_file):
    decisions, outcomes = split(records_file)
    old = Catalog.from_dict(CATALOG_DOC)
    blocked = Catalog.from_dict(block_provider(CATALOG_DOC, "bedrock"))
    report = simulate(decisions, outcomes, old, Policy.from_dict(POLICY_DOC), blocked)
    chat = {d["decision_id"] for d in decisions if d["rule_id"] == "chat-fast"}
    assert set(report.newly_refused) == {d["decision_id"] for d in decisions} - chat
    assert report.counterfactual_low < report.actual_cost
    moved = [c for c in report.changed if c.decision_id in chat]
    assert moved and all(c.after["first"] == "m-third" for c in moved)


def test_cross_family_moves_report_a_cost_range(records_file):
    decisions, outcomes = split(records_file)
    doc = copy.deepcopy(CATALOG_DOC)
    for m in doc["models"]:
        m["family"] = "fam-a" if m["provider"] == "bedrock" else "fam-b"
    old = Catalog.from_dict(doc)
    policy = copy.deepcopy(POLICY_DOC)
    next(r for r in policy["rules"] if r["id"] == "chat-fast")["candidates"].remove("m-small")
    next(r for r in policy["rules"] if r["id"] == "chat-fast")["candidates"].remove("m-medium")
    report = simulate(decisions, outcomes, old, Policy.from_dict(policy), old,
                      TokenFactors(0.8, 1.25))  # fmt: skip
    assert report.changed
    assert report.counterfactual_low < report.counterfactual_high


def test_cost_export_rows_match_schema_and_totals(records_file):
    decisions, outcomes = split(records_file)
    rows = export_rows(decisions, list(outcomes.values()), Catalog.from_dict(CATALOG_DOC))
    validator = Draft202012Validator(
        load_schema("cost-export.schema.json"), format_checker=FormatChecker()
    )
    for row in rows:
        assert sorted(e.message for e in validator.iter_errors(row)) == []
    total = sum(r["model_cost"] + r["fallback_cost"] for r in rows)
    assert total == pytest.approx(sum(o["cost"]["actual"] for o in outcomes.values()))
    assert sum(r["requests"] for r in rows) == 20
    assert any(r["model_id"] == "m-large" and r["requests"] == 0 for r in rows)


def test_cli_verify_replay_simulate_and_export(records_file, capsys):
    p, c = str(GOLDEN / "policy.yaml"), str(GOLDEN / "catalog.yaml")
    assert main(["verify", str(records_file)]) == 0
    assert "40 records, 0 problem(s), 0 without outcome" in capsys.readouterr().out
    assert main(["replay", "--policy", p, "--catalog", c, str(records_file)]) == 0
    assert "20 of 20 decisions replayed exactly" in capsys.readouterr().out
    assert main(["simulate", "--policy", p, "--catalog", c, str(records_file),
                 "--block-provider", "bedrock"]) == 0  # fmt: skip
    out = capsys.readouterr().out
    assert "newly unservable: 16" in out and "outside what the router can measure" in out
    assert main(["export-cost", "--catalog", c, str(records_file)]) == 0
    assert all(json.loads(line) for line in capsys.readouterr().out.splitlines())


def test_cli_verify_catches_a_tampered_file(records_file, tmp_path, capsys):
    lines = records_file.read_text().splitlines()
    record = json.loads(lines[4])
    record["ranked"] = ["m-small"]
    lines[4] = json.dumps(record)
    tampered = tmp_path / "tampered.jsonl"
    tampered.write_text("\n".join(lines) + "\n")
    assert main(["verify", str(tampered)]) == 1
    assert "record hash does not match" in capsys.readouterr().out


def test_a_lost_outcome_write_is_found_by_the_completeness_check(tmp_path):
    from model_router.evidence import missing_outcomes, verify_chain
    from model_router.sinks import SinkError

    class LosesOutcomes(FileSink):
        def append(self, record):
            if record["record_type"] == "outcome":
                raise SinkError("outcome write failed")
            super().append(record)

    path = tmp_path / "records.jsonl"
    policy, catalog = Policy.from_dict(POLICY_DOC), Catalog.from_dict(CATALOG_DOC)
    router = Router(
        policy,
        catalog,
        ConfigRef(doc_hash(POLICY_DOC), doc_hash(CATALOG_DOC), "c" * 40),
        InMemoryStateStore(policy),
        EvidenceLog(ChainWriter("task-1"), LosesOutcomes(path)),
        dispatcher,
        clock=lambda: CLOCK,
        new_id=lambda: "00000000-0000-4000-8000-000000000001",
        trace_ids=lambda: ("3" * 32, "4" * 16),
    )
    result = router.handle(Request("t-app", dict(TRAFFIC[1][1]), 1000, 1000))
    assert result.status == 200
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert verify_chain(records) == []
    assert missing_outcomes(records) == ["00000000-0000-4000-8000-000000000001"]
