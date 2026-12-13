"""Batch 1 acceptance: schemas are valid and validate every example.

Negative cases prove each governance rule in the schemas fires. A schema that
accepts a catalog entry with no approval reference would certify nothing about
it, so every required governance field has a test that removes it.
"""

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_DIR = ROOT / "schema"


def load_schema(name: str) -> Draft202012Validator:
    schema = json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"))
    return Draft202012Validator(schema, format_checker=FormatChecker())


class _NoDatesLoader(yaml.SafeLoader):
    """SafeLoader that leaves dates as strings, as JSON Schema expects."""


_NoDatesLoader.yaml_implicit_resolvers = {
    key: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def config(path: Path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_NoDatesLoader)


def errors(validator: Draft202012Validator, instance) -> list[str]:
    return sorted(e.message for e in validator.iter_errors(instance))


SCHEMAS = sorted(p.name for p in SCHEMA_DIR.glob("*.schema.json"))


@pytest.mark.parametrize("name", SCHEMAS)
def test_schema_is_valid_draft_2020_12(name):
    Draft202012Validator.check_schema(json.loads((SCHEMA_DIR / name).read_text()))


def test_committed_schemas_match_generator():
    result = subprocess.run(
        [sys.executable, str(SCHEMA_DIR / "_build.py")], cwd=ROOT, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    diff = subprocess.run(
        ["git", "diff", "--exit-code", "--", "schema/"], cwd=ROOT, capture_output=True, text=True
    )
    assert diff.returncode == 0, "schema/*.json differs from schema/_build.py output"


EXAMPLES = [
    ("catalog.schema.json", ROOT / "examples/basic/catalog.yaml"),
    ("policy.schema.json", ROOT / "examples/basic/policy.yaml"),
    ("catalog.schema.json", ROOT / "tests/golden/catalog.yaml"),
    ("policy.schema.json", ROOT / "tests/golden/policy.yaml"),
]


@pytest.mark.parametrize(("schema", "path"), EXAMPLES, ids=lambda v: getattr(v, "name", v))
def test_config_examples_validate(schema, path):
    assert errors(load_schema(schema), config(path)) == []


RECORDS = [
    ("decision-record.schema.json", "decision.json"),
    ("outcome-record.schema.json", "outcome.json"),
    ("cost-export.schema.json", "cost-export-row.json"),
]


@pytest.mark.parametrize(("schema", "name"), RECORDS)
def test_record_examples_validate(schema, name):
    record = json.loads((ROOT / "examples/records" / name).read_text())
    assert errors(load_schema(schema), record) == []


def test_example_records_link_by_decision_id():
    decision = json.loads((ROOT / "examples/records/decision.json").read_text())
    outcome = json.loads((ROOT / "examples/records/outcome.json").read_text())
    assert decision["decision_id"] == outcome["decision_id"]
    assert outcome["prev_record_sha256"] == decision["record_sha256"]
    assert outcome["cost"]["reserved"] == decision["reservation"]["hold"]


# ---------------------------------------------------------------- negative cases


def basic_catalog():
    return config(ROOT / "examples/basic/catalog.yaml")


def basic_policy():
    return config(ROOT / "examples/basic/policy.yaml")


@pytest.mark.parametrize("field", ["owner", "risk_tier", "approval_ref", "assessment_ref"])
def test_catalog_rejects_missing_governance_field(field):
    doc = basic_catalog()
    del doc["models"][0][field]
    assert errors(load_schema("catalog.schema.json"), doc)


def test_catalog_rejects_numeric_quality_without_evidence():
    doc = basic_catalog()
    del doc["models"][1]["quality_evidence"]
    assert errors(load_schema("catalog.schema.json"), doc)


def test_catalog_accepts_unevaluated_without_evidence():
    doc = basic_catalog()
    assert doc["models"][0]["quality_tier"] == "unevaluated"
    assert "quality_evidence" not in doc["models"][0]
    assert errors(load_schema("catalog.schema.json"), doc) == []


def test_catalog_requires_members_only_for_prompt_routers():
    doc = basic_catalog()
    doc["models"][0]["kind"] = "prompt_router"
    assert errors(load_schema("catalog.schema.json"), doc)
    doc = basic_catalog()
    doc["models"][0]["members"] = ["example.other-v1"]
    assert errors(load_schema("catalog.schema.json"), doc)


@pytest.mark.parametrize("field", ["currency", "effective_date", "source"])
def test_catalog_rejects_unsourced_price(field):
    doc = basic_catalog()
    del doc["models"][0]["price"][field]
    assert errors(load_schema("catalog.schema.json"), doc)


def test_catalog_rejects_unknown_field():
    doc = basic_catalog()
    doc["models"][0]["favorite"] = True
    assert errors(load_schema("catalog.schema.json"), doc)


def test_policy_requires_review_by_for_observe_mode():
    doc = basic_policy()
    doc["tenants"][0]["mode"] = "observe"
    assert errors(load_schema("policy.schema.json"), doc)
    doc["tenants"][0]["review_by"] = "2027-03-31"
    assert errors(load_schema("policy.schema.json"), doc) == []


def test_policy_requires_cap_for_fail_open():
    doc = basic_policy()
    doc["tenants"][0]["fail_mode"] = "open"
    assert errors(load_schema("policy.schema.json"), doc)


def test_policy_requires_approval_for_egress_exception():
    doc = basic_policy()
    doc["defaults"]["egress_firewall"] = {"mode": "exception"}
    assert errors(load_schema("policy.schema.json"), doc)


def test_policy_downgrade_requires_rule_and_overage_limit():
    doc = basic_policy()
    doc["tenants"][0]["budgets"][0]["on_exhaust"] = "downgrade"
    assert errors(load_schema("policy.schema.json"), doc)


def test_policy_attested_attribute_requires_attesters():
    doc = basic_policy()
    doc["attributes"] = [{"name": "complexity", "values": ["low", "high"], "source": "attested"}]
    assert errors(load_schema("policy.schema.json"), doc)


def test_decision_record_rejects_unknown_reason_code():
    record = json.loads((ROOT / "examples/records/decision.json").read_text())
    bad = copy.deepcopy(record)
    bad["eliminated"][0]["code"] = "E_PREFERENCE"
    assert errors(load_schema("decision-record.schema.json"), bad)


def test_request_headers_reject_undeclared_shape():
    validator = load_schema("request-headers.schema.json")
    assert errors(validator, {"X-Route-Task": "summarize", "X-Route-Attr-complexity": "high"}) == []
    assert errors(validator, {"X-Route-Priority": "high"})
