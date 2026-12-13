"""Every requirement verified in a shipped batch has a test or fixture that names it.

Section 12.3. A requirement with no test is a claim with no evidence behind it.
Batches ship in order; raise SHIPPED as each batch is accepted. Release gates
(verified_in: release) are judged by people, not tests, and are recorded in ROADMAP.md.
"""

import re
from pathlib import Path

import pytest
from conftest import GOLDEN, ROOT, load_yaml

SHIPPED = {"1", "2", "3", "4", "6"}
REGISTER = load_yaml(ROOT / "requirements" / "register.yaml")["requirements"]
MARKER = re.compile(r"requirement\(([^)]*)\)")


def cited_ids() -> set[str]:
    ids = set()
    for fx in load_yaml(GOLDEN / "fixtures.yaml")["fixtures"]:
        ids.update(fx["requirements"])
    for path in Path(ROOT / "tests").glob("test_*.py"):
        for args in MARKER.findall(path.read_text(encoding="utf-8")):
            ids.update(re.findall(r'"([A-Z][A-Z0-9_-]*)"', args))
    return ids


def test_cited_ids_exist_in_register():
    known = {r["id"] for r in REGISTER}
    assert cited_ids() - known == set()


@pytest.mark.parametrize(
    "req", [r for r in REGISTER if r["verified_in"] in SHIPPED], ids=lambda r: r["id"]
)
def test_shipped_requirement_has_a_test(req):
    assert req["id"] in cited_ids(), f"{req['id']} ({req['section']}) has no test or fixture"
