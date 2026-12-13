"""The router CLI: lint, diff, explain and test, end to end on the golden configuration."""

import pytest
from conftest import GOLDEN

from model_router.cli import main

P, C = str(GOLDEN / "policy.yaml"), str(GOLDEN / "catalog.yaml")


def test_lint_passes_on_golden_config(capsys):
    assert main(["lint", "--policy", P, "--catalog", C, "--today", "2026-12-13"]) == 0
    assert "0 error(s)" in capsys.readouterr().out


def test_lint_fails_on_stale_prices(capsys):
    assert main(["lint", "--policy", P, "--catalog", C, "--today", "2027-06-01"]) == 1
    assert "LINT-PRICE-STALE" in capsys.readouterr().out


@pytest.mark.requirement("ERR-BODY")
def test_explain_shows_rule_eliminations_ranking_and_hold(capsys):
    code = main(["explain", "--policy", P, "--catalog", C, "--tenant", "t-app",
                 "--task", "summarize", "--data-class", "internal", "--input-tokens", "1000",
                 "--max-tokens", "1000", "--budget", "50",
                 "--clock", "2026-12-13T12:00:00Z"])  # fmt: skip
    out = capsys.readouterr().out
    assert code == 0
    assert "rule        summarize-cheap" in out
    assert "m-unevaluated    E_QUALITY_FLOOR" in out
    assert "ranked 1    m-small" in out
    assert "hold        0.180000" in out


def test_explain_shows_a_refusal_with_provenance(capsys):
    main(["explain", "--policy", P, "--catalog", C, "--tenant", "t-restricted",
          "--task", "summarize", "--input-tokens", "1000", "--budget", "50",
          "--clock", "2026-12-13T12:00:00Z"])  # fmt: skip
    out = capsys.readouterr().out
    assert "data_class  restricted (defaulted)" in out
    assert "refused     422 E_NO_ELIGIBLE" in out


def test_test_command_runs_golden_fixtures(capsys):
    assert main(["test", "--policy", P, "--catalog", C, str(GOLDEN / "fixtures.yaml")]) == 0
    assert "37 of 37 expectations passed" in capsys.readouterr().out


def test_diff_reports_classification(capsys, tmp_path):
    widened = tmp_path / "policy.yaml"
    widened.write_text((GOLDEN / "policy.yaml").read_text().replace("limit: 100", "limit: 900", 1))
    main(["diff", "--policy", str(widened), "--catalog", C, "--old-policy", P, "--old-catalog", C])
    assert "classification: widening" in capsys.readouterr().out
