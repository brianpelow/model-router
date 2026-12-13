"""Regressions from the independent review of batch 6 (ADR 0019).

Each test uses the reviewer's reproduction inputs. F1 is the load test itself, which runs
in CI; here the harness and the server settings that fixed it are pinned.
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from test_runtime import CLOCK, Rig, fails
from test_server import Server
from test_telemetry import collecting_rig, span_attrs

from model_router import cli
from model_router import telemetry as tm
from model_router.adapters import Step
from model_router.keys import KeyStore
from model_router.local import SetupError, build, issue_key, load_keys
from model_router.server import create_app
from model_router.telemetry import metric_points, resource_spans
from model_router.telemetry_export import TelemetryExporter

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 13, 12, tzinfo=UTC)
SUMMARIZE = {"X-Route-Task": "summarize", "X-Route-Data-Class": "internal"}
BODY = {"model": "fast-small", "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 40}


def env_for(d: Path, **extra) -> dict:
    return {
        "MR_POLICY": str(ROOT / "examples/local/policy.yaml"),
        "MR_CATALOG": str(ROOT / "examples/local/catalog.yaml"),
        "MR_KEYS": str(d / "keys.yaml"),
        "MR_EVIDENCE": str(d / "evidence.jsonl"),
        **extra,
    }


class GW:
    def __init__(self, env, key=None, **kw):
        self.env = env
        self.alarms = []
        self.key = key or issue_key(env["MR_KEYS"], "tenant", "t-demo", 90, NOW)
        self.local = build(env, clock=lambda: NOW, alarm=self.alarms.append,
                           sleep=lambda s: None, **kw)  # fmt: skip
        self.client = TestClient(create_app(self.local.router, self.local.keys, lambda: NOW))

    def post(self, headers=None, body=None):
        h = {"Authorization": f"Bearer {self.key}", **(headers or SUMMARIZE)}
        return self.client.post("/v1/chat/completions", json=body or BODY, headers=h)


def run_cli(capsys, *argv):
    code = cli.main(list(argv))
    return code, capsys.readouterr()


# ------------------------------------------------------------------ F1


@pytest.mark.requirement("SLO-ADDED-LATENCY")
def test_f1_the_load_test_uses_a_provider_that_takes_time(tmp_path):
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("lt6", ROOT / "scripts/loadtest.py")
    lt = importlib.util.module_from_spec(spec)
    sys.modules["lt6"] = lt
    spec.loader.exec_module(lt)
    assert lt.DEFAULT_PROVIDER_LATENCY_S >= 1.0
    script = tmp_path / "p.yaml"
    lt.provider_script(script, ROOT / "examples/local/catalog.yaml", 1.0)
    steps = yaml.safe_load(script.read_text())
    catalog = yaml.safe_load((ROOT / "examples/local/catalog.yaml").read_text())
    assert set(steps) == {m["id"] for m in catalog["models"]}
    assert all(s[0]["delay_s"] == 1.0 for s in steps.values())
    verdict = lt.judge(200, 0.5, [200] * 100, [5.0] * 100, [1.0] * 100, 25.0, 1.0, 230)
    assert (verdict.provider_latency_s, verdict.peak_in_flight) == (1.0, 230)


@pytest.mark.requirement("SLO-ADDED-LATENCY")
def test_f1_requests_never_queue_for_the_frameworks_default_threads():
    """At 200 rps and a 1 s provider, about 200 requests are in flight. Each holds a worker
    thread for the provider call, so the router's pools must be far larger than the 40
    threads the framework allows by default."""
    from model_router import server

    assert server.DEFAULT_MAX_CONCURRENCY >= 1000
    rig = Rig(script={"m-large": [Step(delay_s=0.0)]})
    create_app(rig.router, KeyStore(), lambda: CLOCK, max_concurrency=300)
    assert rig.router.executor._max_workers == 300


@pytest.mark.requirement("SLO-ADDED-LATENCY")
def test_f1_slow_concurrent_requests_all_complete_without_waiting_for_each_other():
    """Sixty requests whose provider takes 0.3 s each, at once, through the HTTP handler.
    With 40 worker threads they would take at least two rounds."""
    import itertools

    server = Server(script={"m-large": [Step()]})
    server.rig.router.sleep = time.sleep
    server.rig.adapter.sleep = time.sleep
    server.rig.adapter.script["m-large"] = [Step(delay_s=0.3)]
    server.rig.router.timer = time.monotonic
    ids = itertools.count()
    server.rig.router.new_id = lambda: f"id-{next(ids)}"
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=60) as pool:
        statuses = list(pool.map(lambda _: server.post().status_code, range(60)))
    elapsed = time.monotonic() - started
    assert statuses == [200] * 60
    assert elapsed < 0.6 * 2, elapsed


# ------------------------------------------------------------------ F2


@pytest.mark.requirement("P5")
def test_f2a_a_last_record_without_its_newline_gets_it_back(tmp_path, capsys):
    env = env_for(tmp_path)
    g = GW(env)
    assert g.post().status_code == 200
    g.local.close()
    evidence = Path(env["MR_EVIDENCE"])
    evidence.write_bytes(evidence.read_bytes()[:-1])  # the newline never reached disk
    g2 = GW(env, key=g.key)
    assert g2.post().status_code == 200
    assert [a.name for a in g2.alarms] == ["evidence_tail_repaired"]
    lines = evidence.read_text().splitlines()
    assert all(line.count('"record_sha256"') == 1 for line in lines)
    code, out = run_cli(capsys, "verify", str(evidence))
    assert code == 0 and "0 problem(s)" in out.out


@pytest.mark.requirement("P5")
def test_f2b_a_torn_last_line_is_set_aside_and_the_chain_continues(tmp_path, capsys):
    env = env_for(tmp_path)
    g = GW(env)
    g.post()
    g.local.close()
    evidence = Path(env["MR_EVIDENCE"])
    good = evidence.read_bytes()
    with evidence.open("ab") as fh:
        fh.write(b'{"schema_version":"1.0","record_ty')
    g2 = GW(env, key=g.key)
    assert g2.post().status_code == 200
    side = tmp_path / f"evidence.jsonl.torn-{len(good)}"
    assert side.read_bytes() == b'{"schema_version":"1.0","record_ty'
    assert evidence.read_bytes().startswith(good)
    code, out = run_cli(capsys, "verify", str(evidence))
    assert code == 0 and "0 problem(s)" in out.out


@pytest.mark.requirement("P5")
def test_f2c_a_last_record_that_fails_its_hash_stops_the_gateway(tmp_path):
    env = env_for(tmp_path)
    g = GW(env)
    g.post()
    g.local.close()
    evidence = Path(env["MR_EVIDENCE"])
    lines = evidence.read_text().splitlines()
    record = json.loads(lines[-1])
    record["cost"]["actual"] = 0
    evidence.write_text("\n".join([*lines[:-1], json.dumps(record)]) + "\n")
    with pytest.raises(SetupError, match="does not match its own hash"):
        GW(env, key=g.key)


def test_f2d_router_commands_name_the_bad_line(tmp_path, capsys):
    path = tmp_path / "e.jsonl"
    path.write_text('{"a": 1}\nnot json\n')
    code, out = run_cli(capsys, "verify", str(path))
    assert code == 2 and f"{path}:2" in out.err


# ------------------------------------------------------------------ F3


@pytest.mark.requirement("P5")
def test_f3_a_second_gateway_on_the_same_evidence_file_does_not_start(tmp_path, capsys):
    env = env_for(tmp_path)
    first = GW(env)
    with pytest.raises(SetupError, match="another gateway is writing"):
        GW(env, key=first.key)
    for _ in range(3):
        assert first.post().status_code == 200
    code, out = run_cli(capsys, "verify", env["MR_EVIDENCE"])
    assert code == 0 and "0 problem(s)" in out.out


# ------------------------------------------------------------------ F4


@pytest.mark.requirement("SLO-ADDED-LATENCY")
def test_f4a_authentication_and_parsing_count_as_added_latency():
    """Through the HTTP handler: time spent authenticating is router-added latency."""
    server = Server()
    got = []
    server.rig.router.telemetry = got.append
    original = server.keys.resolve

    def slow_resolve(*args, **kwargs):
        server.rig.time.sleep(0.007)
        return original(*args, **kwargs)

    server.keys.resolve = slow_resolve
    assert server.post().status_code == 200
    assert got[0].added_latency_s == pytest.approx(0.007)


@pytest.mark.requirement("SLO-ADDED-LATENCY")
def test_f4b_added_latency_ends_at_the_first_dispatch_not_a_fallback():
    slow_failure = Step(delay_s=2.0, error=fails("timeout").error)
    rig, got = collecting_rig(script={"m-large": [slow_failure]})
    assert rig.send().status == 200
    (t,) = got
    assert len(t.outcome["attempts"]) == 2
    assert t.added_latency_s == pytest.approx(0.0)


@pytest.mark.requirement("OBS-OFF-PATH")
def test_f4c_a_full_queue_returns_at_once():
    exporter = TelemetryExporter(lambda path, body: None, max_queue=1)
    rig, got = collecting_rig()
    rig.send()
    exporter(got[0])
    started = time.perf_counter()
    for _ in range(50):
        exporter(got[0])
    assert time.perf_counter() - started < 0.05
    assert exporter.dropped == 50


# ------------------------------------------------------------------ F5


@pytest.mark.requirement("P9", "OBS-GENAI-CONVENTIONS")
def test_f5_an_observe_mode_request_that_was_served_is_not_a_failure(tmp_path, capsys):
    pol = yaml.safe_load((ROOT / "examples/local/policy.yaml").read_text())
    pol["rules"][0]["constraints"]["max_cost_per_request"] = 0.0000001  # enforce would refuse
    (tmp_path / "policy.yaml").write_text(yaml.safe_dump(pol))
    env = env_for(tmp_path, MR_POLICY=str(tmp_path / "policy.yaml"))
    got = []
    observe_key = issue_key(env["MR_KEYS"], "tenant", "t-observe", 90, NOW)
    g = GW(env, key=observe_key, telemetry=got.append)
    response = g.post()
    assert response.status_code == 200
    route = resource_spans(got)["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    attrs = span_attrs(route)
    assert route["status"]["code"] == tm.STATUS_OK
    assert attrs[tm.ROUTER_STATUS] == "200" and tm.ROUTER_REFUSAL_CODE not in attrs
    assert attrs[tm.ROUTER_WOULD_REFUSE] == "E_NO_ELIGIBLE"
    code, out = run_cli(capsys, "records", env["MR_EVIDENCE"], "--summary")
    summary = json.loads(out.out)
    assert summary["by_result"] == {"served": 1}
    assert summary["would_refuse"] == {"E_NO_ELIGIBLE": 1}


# ------------------------------------------------------------------ F6


@pytest.mark.requirement("OBS-GENAI-CONVENTIONS")
def test_f6_failed_attempts_carry_error_type_and_unreported_usage_is_not_exported():
    from model_router.adapters import ProviderError

    unreported = Step(error=ProviderError("throttled", "no usage", None, None))
    rig, got = collecting_rig(script={"m-large": [unreported]})
    rig.send()
    points = metric_points(got[0])
    durations = [p for p in points if p[0] == tm.METRIC_OPERATION_DURATION]
    failed, served = durations
    assert failed[2][tm.ERROR_TYPE] == "throttled" and tm.ERROR_TYPE not in served[2]
    usage = [p for p in points if p[0] == tm.METRIC_TOKEN_USAGE]
    assert len(usage) == 2  # input and output for the served attempt only
    span = resource_spans(got)["resourceSpans"][0]["scopeSpans"][0]["spans"][1]
    assert tm.GEN_AI_USAGE_INPUT_TOKENS not in span_attrs(span)


# ------------------------------------------------------------------ F7: see test_docs


# ------------------------------------------------------------------ F8


def test_f8_concurrent_key_issues_store_every_key_they_print(tmp_path):
    path = tmp_path / "keys.yaml"

    def issue(i):
        try:
            return issue_key(path, "tenant", f"t-{i}", 30, NOW)
        except Exception as exc:  # noqa: BLE001 - the test reports any failure
            return exc

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(issue, range(16)))
    assert all(isinstance(r, str) for r in results), results
    store = load_keys(path)
    assert all(store.resolve(k, "tenant", NOW) == f"t-{i}" for i, k in enumerate(results))


# ------------------------------------------------------------------ F9


def test_f9_lost_telemetry_raises_one_rate_limited_alarm():
    alarms = []
    clock = [0.0]

    def down(path, body):
        raise OSError("collector down")

    exporter = TelemetryExporter(down, alarm=lambda n, d: alarms.append((n, d)),
                                 timer=lambda: clock[0])  # fmt: skip
    rig, got = collecting_rig()
    for _ in range(5):
        rig.send()
    for t in got:
        exporter(t)
        exporter.flush()
    assert exporter.failed >= 5
    assert [n for n, _ in alarms] == ["telemetry_lost"]
    clock[0] = 61.0
    exporter(got[0])
    exporter.flush()
    assert len(alarms) == 2 and "failed=" in alarms[-1][1]


def test_f9_the_drop_count_is_exact_under_concurrency():
    exporter = TelemetryExporter(lambda p, b: None, max_queue=1)
    rig, got = collecting_rig()
    rig.send()
    threads = [threading.Thread(target=lambda: [exporter(got[0]) for _ in range(200)])
               for _ in range(8)]  # fmt: skip
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert exporter.dropped == 8 * 200 - 1


# ------------------------------------------------------------------ F10


def test_f10_the_gateways_fake_adapter_keeps_no_history(tmp_path):
    g = GW(env_for(tmp_path))
    for _ in range(20):
        g.post()
    adapter = g.local.router.adapters["fake"]
    assert adapter.calls == [] and adapter.traceparents == []


# ------------------------------------------------------------------ F11


@pytest.mark.requirement("DOC-NIST-MAPPING")
def test_f11_every_router_command_the_docs_cite_exists():
    import re

    from model_router.cli import build_parser

    commands = set(build_parser()._subparsers._group_actions[0].choices)
    for doc in ("docs/nist-ai-rmf-mapping.md", "docs/migration.md", "docs/framework.md",
                "docs/threat-model.md", "docs/concept.md"):  # fmt: skip
        text = (ROOT / doc).read_text(encoding="utf-8")
        for cmd in re.findall(r"`router ([a-z-]+)", text):
            assert cmd in commands, f"{doc} cites router {cmd}"
        assert "router lint --diff" not in text, doc
