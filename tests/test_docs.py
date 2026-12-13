"""The batch 6 docs keep their structural promises (framework 6.3, 6.5, 7.1, 8.3, 10, 12.1).

These tests check structure against the framework and the code, never prose: every
failure mode has a runbook, every alarm the code raises is indexed, every threat has its
attack path, control, test and residual risk, and every test a doc cites exists.
"""

import ast
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
OPS = DOCS / "operations"
FRAMEWORK = (DOCS / "framework.md").read_text(encoding="utf-8")
ALARMS = yaml.safe_load((OPS / "alarms.yaml").read_text(encoding="utf-8"))
RUNBOOK_HEADINGS = [
    "## Signal",
    "## What the router is already doing",
    "## Triage",
    "## Mitigate",
    "## Never",
    "## Recovered when",
]
# Section 6.5's required alarms and section 7.2's detections, named as alarms.yaml names them.
REQUIRED = {
    "burn_rate",
    "fallback_rate",
    "breaker_opens",
    "evidence_buffer_depth",
    "oldest_buffered_record_age",
    "control_plane_refresh_age",
    "state_store_latency",
    "chain_gap",
    "price_stale_count",
    "unknown_provider_model",
}
DETECTIONS = {
    "auth_failure_spike",
    "unexplained_control_plane_write",
    "data_class_or_residency_spike",
    "observe_would_refuse",
    "unknown_provider_model",
    "chain_gap",
    "config_hash_change_outside_deploy",
    "budget_burn_anomaly",
}


def section(heading: str, until: str) -> str:
    start = FRAMEWORK.index(heading)
    return FRAMEWORK[start : FRAMEWORK.index(until, start)]


def table_first_column(text: str) -> list[str]:
    rows = [line for line in text.splitlines() if line.startswith("| ")]
    return [row.split("|")[1].strip() for row in rows[1:] if not row.startswith("|---")]


def alarm_names_in_code() -> set[str]:
    """String literals passed first to Alarm(...) or to any *alarm(...) call."""
    names = set()
    for path in (ROOT / "src" / "model_router").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            first = node.args[0]
            literal = isinstance(first, ast.Constant) and isinstance(first.value, str)
            if (name == "Alarm" or name.endswith("alarm")) and literal:
                names.add(first.value)
    return names


# ------------------------------------------------------------------ runbooks


@pytest.mark.requirement("OPS-RUNBOOKS")
def test_every_failure_mode_in_section_6_3_has_a_runbook():
    modes = table_first_column(section("### 6.3", "Recovery objectives"))
    mapped = {m["mode"]: m["runbook"] for m in ALARMS["failure_modes"]}
    assert set(modes) == set(mapped), set(modes) ^ set(mapped)
    for runbook in mapped.values():
        assert (OPS / runbook).is_file(), runbook


@pytest.mark.requirement("OPS-RUNBOOKS")
def test_every_alarm_the_code_raises_is_indexed_with_a_runbook():
    indexed = {a["name"] for a in ALARMS["alarms"]}
    found = alarm_names_in_code()
    assert found, "the scan found no alarms, so it is not scanning what it claims"
    assert found <= indexed, found - indexed
    for a in ALARMS["alarms"]:
        if a["name"] in found:
            assert a["source"] == "code" and a["wired"] in {"local", "batch 5"}


@pytest.mark.requirement("OPS-RUNBOOKS")
def test_an_alarm_marked_local_can_fire_in_the_local_gateway(tmp_path):
    """The control-plane cache is the only raiser of control_plane_refresh_failed, and the
    local gateway has none, so that alarm must not claim to fire locally."""
    from model_router.local import build

    env = {
        "MR_POLICY": str(ROOT / "examples/local/policy.yaml"),
        "MR_CATALOG": str(ROOT / "examples/local/catalog.yaml"),
        "MR_KEYS": str(tmp_path / "k.yaml"),
        "MR_EVIDENCE": str(tmp_path / "e.jsonl"),
    }
    local = build(env, alarm=lambda a: None)
    try:
        wired = {a["name"]: a["wired"] for a in ALARMS["alarms"]}
        raised_by = {}
        for path in (ROOT / "src" / "model_router").rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            for name in wired:
                if f'"{name}"' in source:
                    raised_by.setdefault(name, set()).add(path.name)
        if local.router.control_plane is None:
            for name, modules in raised_by.items():
                if modules == {"control.py"}:
                    assert wired[name] == "batch 5", name
    finally:
        local.close()


@pytest.mark.requirement("OPS-RUNBOOKS")
def test_every_required_alarm_and_detection_links_to_a_runbook_that_exists():
    by_name = {a["name"]: a for a in ALARMS["alarms"]}
    assert set(by_name) >= REQUIRED | DETECTIONS, (REQUIRED | DETECTIONS) - set(by_name)
    for a in ALARMS["alarms"]:
        assert (OPS / a["runbook"]).is_file(), a
        assert a["source"] in {"code", "required", "detection"}


@pytest.mark.requirement("OPS-RUNBOOKS")
@pytest.mark.parametrize(
    "runbook", sorted(p.name for p in OPS.glob("*.md") if p.name != "README.md")
)
def test_each_runbook_has_the_same_sections_in_order(runbook):
    text = (OPS / runbook).read_text(encoding="utf-8")
    positions = [text.find(h) for h in RUNBOOK_HEADINGS]
    assert all(p >= 0 for p in positions), runbook
    assert positions == sorted(positions), runbook
    referenced = {a["runbook"] for a in ALARMS["alarms"]} | {
        m["runbook"] for m in ALARMS["failure_modes"]
    }
    assert runbook in referenced, f"{runbook} is not linked from any alarm or failure mode"


@pytest.mark.requirement("OPS-RUNBOOKS")
def test_the_operations_index_links_every_runbook():
    index = (OPS / "README.md").read_text(encoding="utf-8")
    for p in OPS.glob("*.md"):
        if p.name != "README.md":
            assert f"]({p.name})" in index, p.name


# ------------------------------------------------------------------ threat model


THREATS = table_first_column(section("### 7.1", "### 7.2"))
THREAT_DOC = (DOCS / "threat-model.md").read_text(encoding="utf-8")


def threat_block(name: str) -> str:
    start = THREAT_DOC.index(f"### {name}\n")
    end = THREAT_DOC.find("\n### ", start + 4)
    return THREAT_DOC[start : end if end > 0 else THREAT_DOC.index("## Residual risks")]


@pytest.mark.requirement("DOC-THREAT-MODEL")
@pytest.mark.parametrize("threat", THREATS)
def test_each_section_7_1_threat_has_path_control_test_and_residual(threat):
    block = threat_block(threat)
    for field in ("Status:", "Attack path:", "Control:", "Proving tests:", "Residual risk:"):
        assert f"\n{field}" in block, (threat, field)


@pytest.mark.requirement("DOC-THREAT-MODEL")
def test_every_threat_requirement_is_covered_and_every_cited_test_exists():
    register = yaml.safe_load((ROOT / "requirements/register.yaml").read_text())["requirements"]
    for r in register:
        if r["id"].startswith("THR-"):
            assert r["id"] in THREAT_DOC, r["id"]
    cited = re.findall(r"`(test_\w+\.py)::(\w+)`", THREAT_DOC)
    assert cited
    for file, func in cited:
        source = (ROOT / "tests" / file).read_text(encoding="utf-8")
        assert re.search(rf"^def {func}\(", source, re.M), f"{file}::{func} does not exist"


@pytest.mark.requirement("DOC-THREAT-MODEL")
def test_the_appendix_d_residual_risks_are_stated():
    residual = THREAT_DOC[THREAT_DOC.index("## Residual risks") :]
    assert len(re.findall(r"^\d\. ", residual, re.M)) == 5


# ------------------------------------------------------------------ NIST mapping


@pytest.mark.requirement("DOC-NIST-MAPPING")
def test_each_section_8_3_control_maps_to_the_rmf_functions():
    controls = table_first_column(section("### 8.3", "### 8.4"))
    text = (DOCS / "nist-ai-rmf-mapping.md").read_text(encoding="utf-8")
    rows = {
        row.split("|")[1].strip(): row
        for row in text.splitlines()
        if row.startswith("| ") and not row.startswith("|---")
    }
    for control in controls:
        assert control in rows, control
        cells = [c.strip() for c in rows[control].split("|")[2:6]]
        assert any(cells), control
        assert all(re.fullmatch(r"((GOVERN|MAP|MEASURE|MANAGE) \d(, )?)*", c) for c in cells)


# ------------------------------------------------------------------ migration guide


@pytest.mark.requirement("DX-MIGRATION-GUIDE")
def test_the_migration_guide_covers_the_translation_gaps_and_retries():
    text = (DOCS / "migration.md").read_text(encoding="utf-8")
    for heading in ("### Tools", "### JSON mode", "### Streaming", "## What changes in responses"):
        assert heading in text, heading
    assert "## Set `max_retries` to 0 or 1" in text
    assert re.search(r"max_retries=[01],", text)
    sample = yaml.safe_load((ROOT / "examples/sample-app/config.router.yaml").read_text())
    assert sample["max_retries"] in (0, 1)


@pytest.mark.requirement("DX-MIGRATION-GUIDE")
def test_the_migration_guide_names_every_code_a_caller_can_receive():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    refusal = agents[agents.index("Refusal codes:") : agents.index("The core imports")]
    codes = set(re.findall(r"`(E_[A-Z_]+)`", refusal))
    text = (DOCS / "migration.md").read_text(encoding="utf-8")
    assert codes and {c for c in codes if f"`{c}`" not in text} == set()


# ------------------------------------------------------------------ layout and templates


@pytest.mark.requirement("DOC-LAYOUT")
def test_docs_hold_what_section_12_1_lists():
    for path in (
        "concept.md",
        "operations/README.md",
        "threat-model.md",
        "migration.md",
        "nist-ai-rmf-mapping.md",
    ):
        assert (DOCS / path).is_file(), path


@pytest.mark.requirement("DOC-LAYOUT")
def test_relative_links_in_the_new_docs_resolve():
    pages = [DOCS / "concept.md", DOCS / "migration.md", OPS / "README.md",
             ROOT / "examples/local/README.md", ROOT / "examples/sample-app/README.md"]  # fmt: skip
    for page in pages:
        for target in re.findall(r"\]\(([^)#:]+)\)", page.read_text(encoding="utf-8")):
            assert (page.parent / target).exists(), f"{page.name} links to missing {target}"


@pytest.mark.requirement("DX-ISSUE-TEMPLATES")
@pytest.mark.parametrize(
    "file, name",
    [("refused.yml", "Refused and I don't know why"), ("lint-wrong.yml", "Lint was wrong")],
)
def test_issue_templates_cover_refusals_and_lint(file, name):
    form = yaml.safe_load((ROOT / ".github/ISSUE_TEMPLATE" / file).read_text())
    assert form["name"] == name
    assert any(field.get("validations", {}).get("required") for field in form["body"])
