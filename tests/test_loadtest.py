"""The load-test harness measures what section 6.1 defines, and judges it honestly.

The load test itself runs in CI (`load` job) against a real server at 200 requests per
second. These tests check the harness: its percentile, its open-loop schedule, how it
reads the router's own latency measurement, and what it counts as a pass.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml
from test_telemetry import collecting_rig

from model_router.telemetry import resource_spans

ROOT = Path(__file__).resolve().parents[1]


def harness():
    spec = importlib.util.spec_from_file_location("loadtest", ROOT / "scripts" / "loadtest.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["loadtest"] = module  # dataclasses resolve the module by name
    spec.loader.exec_module(module)
    return module


lt = harness()


@pytest.mark.requirement("SLO-ADDED-LATENCY")
def test_percentile_is_nearest_rank_and_never_interpolates_downward():
    values = list(range(1, 101))
    assert lt.percentile(values, 99) == 99
    assert lt.percentile(values, 50) == 50
    assert lt.percentile([5.0], 99) == 5.0
    # With 10 samples, p99 is the slowest one.
    assert lt.percentile([1] * 9 + [40], 99) == 40
    with pytest.raises(ValueError):
        lt.percentile([], 99)


@pytest.mark.requirement("SLO-ADDED-LATENCY")
def test_the_schedule_is_open_loop_at_the_target_rate():
    offsets = lt.schedule(200, 30)
    assert len(offsets) == 6000
    assert offsets[1] - offsets[0] == pytest.approx(1 / 200)
    assert offsets[-1] < 30


@pytest.mark.requirement("SLO-ADDED-LATENCY")
def test_the_poisson_schedule_is_random_and_repeatable_at_the_target_rate():
    """Bursty arrivals (ADR 0020, review finding 2): evenly spaced requests hide the
    queueing that real bursts cause."""
    offsets = lt.schedule(200, 30, "poisson")
    assert offsets == lt.schedule(200, 30, "poisson")  # seeded
    assert len(offsets) == 6000
    assert 28 < offsets[-1] < 32  # mean rate 200 per second
    gaps = [b - a for a, b in zip(offsets, offsets[1:], strict=False)]
    assert min(gaps) < 0.0005 and max(gaps) > 0.02  # bursts and lulls, not a metronome
    with pytest.raises(ValueError):
        lt.schedule(200, 30, "bursty")


@pytest.mark.requirement("SLO-ADDED-LATENCY")
def test_the_harness_reads_the_routers_own_measurement_for_the_measured_requests(tmp_path):
    rig, got = collecting_rig()
    for _ in range(3):
        rig.send()
    traces = tmp_path / "traces.jsonl"
    traces.write_text("\n".join(json.dumps(resource_spans([t])) for t in got) + "\n")
    measured = {got[1].decision["decision_id"], got[2].decision["decision_id"]}
    values = lt.added_latencies(traces, measured)
    assert len(values) == 2  # the first request is left out, like a warm-up
    assert values == [pytest.approx(t.added_latency_s * 1000, abs=1e-3) for t in got[1:]]


@pytest.mark.requirement("SLO-ADDED-LATENCY")
@pytest.mark.parametrize(
    "statuses, added, rate, passed, reason",
    [
        ([200] * 100, [1.0] * 100, 200, True, None),
        ([200] * 100, [1.0] * 98 + [30.0, 30.0], 200, False, "p99"),
        ([200] * 99 + [503], [1.0] * 99, 200, False, "did not return 200"),
        ([200] * 100, [1.0] * 100, 100, False, "under 95 percent"),
        ([200] * 100, [1.0] * 90, 200, False, "reported latency"),
        ([200] * 100, [1.0] * 99 + [25.0], 200, True, None),  # p99 is the 99th of 100
        ([200] * 100, [1.0] * 98 + [25.0, 25.0], 200, False, "not under 25"),
    ],
)
def test_the_verdict(statuses, added, rate, passed, reason):
    # 100 requests over half a second is 200 rps achieved.
    verdict = lt.judge(200, 100 / rate, statuses, [5.0] * len(statuses), added)
    assert verdict.passed is passed
    if reason:
        assert any(reason in r for r in verdict.reasons)


@pytest.mark.requirement("SLO-ADDED-LATENCY")
def test_ci_runs_the_load_test_at_the_default_rate_against_the_objective():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    runs = "\n".join(s.get("run", "") for s in workflow["jobs"]["load"]["steps"])
    assert "scripts/loadtest.py --rate 200" in runs
    assert lt.DEFAULT_RATE == 200 and lt.OBJECTIVE_MS == 25.0
