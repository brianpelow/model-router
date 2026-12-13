"""The runnable local gateway: wiring from environment, keys, records and scripted faults.

Framework sections 10.1, 10.4, 11.3 and 13 (batch 6), ADR 0018. The gateway runs in
process through FastAPI's test client, so there is no network and no port.
"""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from model_router import cli
from model_router.local import SetupError, build, issue_key, load_keys, resume_chain
from model_router.server import create_app

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 13, 12, tzinfo=UTC)
SUMMARIZE = {"X-Route-Task": "summarize", "X-Route-Data-Class": "internal"}
BODY = {"model": "fast-small", "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 40}


class Gateway:
    def __init__(self, tmp_path: Path, **env):
        self.dir = tmp_path
        self.env = {
            "MR_POLICY": str(ROOT / "examples/local/policy.yaml"),
            "MR_CATALOG": str(ROOT / "examples/local/catalog.yaml"),
            "MR_KEYS": str(tmp_path / "keys.yaml"),
            "MR_EVIDENCE": str(tmp_path / "evidence.jsonl"),
            **env,
        }
        self.key = issue_key(self.env["MR_KEYS"], "tenant", "t-demo", 90, NOW)
        self.observe_key = issue_key(self.env["MR_KEYS"], "tenant", "t-observe", 90, NOW)
        self.local = build(self.env, clock=lambda: NOW, alarm=lambda a: None,
                           sleep=lambda s: None)  # fmt: skip
        self.client = TestClient(create_app(self.local.router, self.local.keys, lambda: NOW))

    def post(self, headers=None, body=None, key=None):
        h = {"Authorization": f"Bearer {key or self.key}", **(headers or {})}
        return self.client.post("/v1/chat/completions", json=body or BODY, headers=h)

    @property
    def evidence(self) -> str:
        return self.env["MR_EVIDENCE"]

    def records(self) -> list[dict]:
        return [json.loads(x) for x in Path(self.evidence).read_text().splitlines()]


def run_cli(capsys, *argv) -> str:
    assert cli.main(list(argv)) == 0
    return capsys.readouterr().out


# ------------------------------------------------------------------ a clean start


@pytest.mark.requirement("DX-QUICKSTART", "P5")
def test_the_demo_configuration_routes_a_request_and_records_it(tmp_path, capsys):
    gw = Gateway(tmp_path)
    response = gw.post(SUMMARIZE)
    assert response.status_code == 200
    decision_id = response.headers["x-route-decision-id"]
    assert response.headers["x-route-model"] == "fast-small"
    kinds = [r["record_type"] for r in gw.records()]
    assert kinds == ["decision", "outcome"]
    assert "0 problem(s)" in run_cli(capsys, "verify", gw.evidence)
    out = run_cli(capsys, "replay", "--policy", gw.env["MR_POLICY"], "--catalog",
                  gw.env["MR_CATALOG"], gw.evidence)  # fmt: skip
    assert "1 of 1 decisions replayed exactly" in out
    assert decision_id in run_cli(capsys, "records", gw.evidence, "--tenant", "t-demo")


@pytest.mark.requirement("DX-QUICKSTART")
def test_the_demo_configuration_lints_clean_on_the_day_it_was_priced(capsys):
    out = run_cli(capsys, "lint", "--policy", "examples/local/policy.yaml", "--catalog",
                  "examples/local/catalog.yaml", "--today", "2026-12-13")  # fmt: skip
    assert "0 error(s)" in out


@pytest.mark.requirement("P5")
def test_a_restart_continues_the_chain_under_a_new_epoch(tmp_path, capsys):
    gw = Gateway(tmp_path)
    gw.post(SUMMARIZE)
    gw.local.close()  # the first process stops and releases the evidence file
    again = build(gw.env, clock=lambda: NOW, alarm=lambda a: None, sleep=lambda s: None)
    client = TestClient(create_app(again.router, again.keys, lambda: NOW))
    h = {"Authorization": f"Bearer {gw.key}", **SUMMARIZE}
    assert client.post("/v1/chat/completions", json=BODY, headers=h).status_code == 200
    records = gw.records()
    assert [r["chain_epoch"] for r in records] == [1, 1, 2, 2]
    assert records[2]["prev_record_sha256"] == records[1]["record_sha256"]
    assert "0 problem(s)" in run_cli(capsys, "verify", gw.evidence)


def test_an_evidence_file_from_another_writer_is_refused(tmp_path):
    gw = Gateway(tmp_path)
    gw.post(SUMMARIZE)
    with pytest.raises(SetupError, match="belongs to writer"):
        resume_chain(Path(gw.evidence), "someone-else")


def test_a_configuration_that_fails_its_checks_does_not_start(tmp_path):
    policy = yaml.safe_load((ROOT / "examples/local/policy.yaml").read_text())
    policy["rules"] = policy["rules"][:-1]  # no catch-all
    bad = tmp_path / "policy.yaml"
    bad.write_text(yaml.safe_dump(policy))
    with pytest.raises(SetupError, match="router lint"):
        build({"MR_POLICY": str(bad), "MR_CATALOG": str(ROOT / "examples/local/catalog.yaml"),
               "MR_KEYS": str(tmp_path / "k.yaml"), "MR_EVIDENCE": str(tmp_path / "e.jsonl")},
              alarm=lambda a: None)  # fmt: skip


def test_an_openai_compatible_catalog_needs_a_base_url(tmp_path):
    catalog = yaml.safe_load((ROOT / "examples/local/catalog.yaml").read_text())
    catalog["models"][0]["provider"] = "openai_compatible"
    path = tmp_path / "catalog.yaml"
    path.write_text(yaml.safe_dump(catalog))
    with pytest.raises(SetupError, match="MR_OPENAI_BASE_URL"):
        build({"MR_POLICY": str(ROOT / "examples/local/policy.yaml"), "MR_CATALOG": str(path),
               "MR_KEYS": str(tmp_path / "k.yaml"), "MR_EVIDENCE": str(tmp_path / "e.jsonl")},
              alarm=lambda a: None)  # fmt: skip


# ------------------------------------------------------------------ keys


def test_keys_are_issued_once_and_only_their_hash_is_stored(tmp_path):
    path = tmp_path / "keys.yaml"
    key = issue_key(path, "tenant", "t-demo", 30, NOW)
    text = path.read_text()
    assert key.startswith("mr_") and key not in text
    assert load_keys(path).resolve(key, "tenant", NOW) == "t-demo"
    assert load_keys(path).resolve(key, "tenant", NOW + timedelta(days=31)) is None
    with pytest.raises(ValueError):
        issue_key(path, "tenant", "t-demo", 365, NOW)


def test_the_keys_command_prints_the_key_and_writes_only_its_hash(tmp_path, capsys):
    path = tmp_path / "keys.yaml"
    out = run_cli(capsys, "keys", "issue", "t-demo", "--keys", str(path)).strip()
    assert re.fullmatch(r"mr_[A-Za-z0-9_-]+", out)
    assert out not in path.read_text()


# ------------------------------------------------------------------ records and header rates


@pytest.mark.requirement("DX-TENANT-RECORDS")
def test_records_show_a_tenant_only_its_own_decisions_and_spend(tmp_path, capsys):
    gw = Gateway(tmp_path)
    mine = gw.post(SUMMARIZE).headers["x-route-decision-id"]
    theirs = gw.post(SUMMARIZE, key=gw.observe_key).headers["x-route-decision-id"]
    out = run_cli(capsys, "records", gw.evidence, "--tenant", "t-demo")
    assert mine in out and theirs not in out
    rows = [json.loads(x) for x in run_cli(capsys, "records", gw.evidence, "--tenant",
                                           "t-demo", "--json").splitlines()]  # fmt: skip
    assert [r["decision_id"] for r in rows] == [mine]
    assert rows[0]["served_by"] == "fast-small" and rows[0]["cost"] > 0


@pytest.mark.requirement("DX-HEADER-RATE", "P9")
def test_observe_mode_records_give_the_supplied_versus_defaulted_header_rate(tmp_path, capsys):
    gw = Gateway(tmp_path)
    gw.post(SUMMARIZE, key=gw.observe_key)  # both headers supplied
    gw.post({"X-Route-Task": "summarize"}, key=gw.observe_key)  # data class defaulted
    gw.post({}, key=gw.observe_key)  # both defaulted
    summary = json.loads(run_cli(capsys, "records", gw.evidence, "--tenant", "t-observe",
                                 "--mode", "observe", "--summary"))  # fmt: skip
    rates = summary["attribute_provenance"]
    assert summary["decisions"] == 3
    assert rates["task_type"]["supplied"] == pytest.approx(2 / 3, abs=1e-4)
    assert rates["data_class"]["supplied"] == pytest.approx(1 / 3, abs=1e-4)
    assert rates["data_class"]["defaulted"] == pytest.approx(2 / 3, abs=1e-4)
    # Observe mode sent each request where the caller named, and spend was charged.
    assert all(r.get("observe_dispatch") == "fast-small" for r in gw.records()
               if r["record_type"] == "decision")  # fmt: skip


# ------------------------------------------------------------------ scripted faults


@pytest.mark.requirement("DX-SCRIPTED-FAULTS")
def test_the_demo_fault_script_makes_the_code_rule_fall_back(tmp_path):
    gw = Gateway(tmp_path, MR_FAKE_SCRIPT=str(ROOT / "examples/local/faults.yaml"))
    response = gw.post({"X-Route-Task": "code", "X-Route-Data-Class": "internal"})
    assert response.status_code == 200
    assert response.headers["x-route-model"] == "careful-large"
    outcome = gw.records()[-1]
    assert [(a["model"], a["outcome"]) for a in outcome["attempts"]] == [
        ("balanced-medium", "throttled"),
        ("careful-large", "ok"),
    ]


@pytest.mark.requirement("DX-SCRIPTED-FAULTS")
@pytest.mark.parametrize(
    "step, status, code",
    [
        ({"error": "timeout"}, 503, "E_ALL_UNAVAILABLE"),
        ({"error": "throttled", "retry_after": 2}, 503, "E_ALL_UNAVAILABLE"),
        ({"error": "server_error"}, 503, "E_ALL_UNAVAILABLE"),
        ({"error": "client_error"}, 502, "E_PROVIDER_REJECTED"),
    ],
)
def test_each_scripted_fault_reaches_the_caller_with_its_code(tmp_path, step, status, code):
    script = tmp_path / "faults.yaml"
    script.write_text(yaml.safe_dump({"fast-small": [step], "balanced-medium": [step]}))
    gw = Gateway(tmp_path, MR_FAKE_SCRIPT=str(script))
    response = gw.post(SUMMARIZE)
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)


@pytest.mark.requirement("DX-SCRIPTED-FAULTS")
def test_a_scripted_mid_stream_cut_ends_the_stream_with_an_error_event(tmp_path):
    script = tmp_path / "faults.yaml"
    script.write_text(yaml.safe_dump({"fast-small": [{"error": "server_error", "drop_after": 1}]}))
    gw = Gateway(tmp_path, MR_FAKE_SCRIPT=str(script))
    response = gw.post(SUMMARIZE, body={**BODY, "stream": True})
    events = [line for line in response.text.splitlines() if line.startswith("data:")]
    assert response.status_code == 200
    assert json.loads(events[-1][5:])["error"]["code"] == "E_STREAM_INTERRUPTED"


# ------------------------------------------------------------------ telemetry in the gateway


@pytest.mark.requirement("OBS-GENAI-CONVENTIONS")
def test_the_gateway_exports_traces_to_a_file_when_asked(tmp_path):
    gw = Gateway(tmp_path, MR_TELEMETRY=f"file:{tmp_path / 'telemetry'}")
    gw.post(SUMMARIZE)
    gw.local.close()
    spans = [s for line in (tmp_path / "telemetry/traces.jsonl").read_text().splitlines()
             for s in json.loads(line)["resourceSpans"][0]["scopeSpans"][0]["spans"]]  # fmt: skip
    assert {s["name"] for s in spans} == {"model_router.route", "chat demo.fast-small-v1"}


def test_an_unknown_telemetry_target_does_not_start(tmp_path):
    with pytest.raises(SetupError, match="MR_TELEMETRY"):
        Gateway(tmp_path, MR_TELEMETRY="carrier-pigeon:coop")
