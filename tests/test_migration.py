"""A sample application migrates to the router by configuration only (framework 10.1, 10.3, 13).

The same `examples/sample-app/app.py` runs against a stand-in OpenAI-compatible provider
and against the router, with the stock OpenAI SDK. Only the configuration file differs.
No network: both servers run in process behind FastAPI's test client.
"""

import ast
import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path

import openai
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from model_router.local import build, issue_key
from model_router.server import create_app

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "examples" / "sample-app"
NOW = datetime(2026, 12, 13, 12, tzinfo=UTC)
TICKET = "The export button on the billing page does nothing when clicked."


def sample_app():
    spec = importlib.util.spec_from_file_location("sample_app", APP_DIR / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def provider_app(seen: list) -> FastAPI:
    """A stand-in OpenAI-compatible provider that answers any chat completion."""
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def chat(request: dict):
        seen.append(request)
        return {
            "id": "chatcmpl-provider",
            "object": "chat.completion",
            "created": 0,
            "model": request["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "Export button is broken."},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 6, "total_tokens": 26},
        }

    return app


def router_client(tmp_path, monkeypatch, **env):
    settings = {
        "MR_POLICY": str(ROOT / "examples/local/policy.yaml"),
        "MR_CATALOG": str(ROOT / "examples/local/catalog.yaml"),
        "MR_KEYS": str(tmp_path / "keys.yaml"),
        "MR_EVIDENCE": str(tmp_path / "evidence.jsonl"),
        **env,
    }
    key = issue_key(settings["MR_KEYS"], "tenant", "t-demo", 90, NOW)
    monkeypatch.setenv("ROUTER_API_KEY", key)
    local = build(settings, clock=lambda: NOW, alarm=lambda a: None, sleep=lambda s: None)
    return TestClient(create_app(local.router, local.keys, lambda: NOW)), settings


@pytest.mark.requirement("DX-CONFIG-MIGRATION", "P6")
def test_the_same_app_runs_direct_and_behind_the_router_with_only_config_changed(
    tmp_path, monkeypatch
):
    app = sample_app()
    direct = app.load_config(APP_DIR / "config.direct.yaml")
    routed = app.load_config(APP_DIR / "config.router.yaml")

    seen: list = []
    monkeypatch.setenv("PROVIDER_API_KEY", "provider-test-key")
    provider = TestClient(provider_app(seen), base_url="https://provider.example.com")
    assert app.summarize(TICKET, direct, http_client=provider)
    assert seen[-1]["model"] == "demo.fast-small-v1"

    router, settings = router_client(tmp_path, monkeypatch)
    router.base_url = "http://127.0.0.1:8080"
    assert app.summarize(TICKET, routed, http_client=router)
    records = [json.loads(x) for x in Path(settings["MR_EVIDENCE"]).read_text().splitlines()]
    decision = records[0]
    assert decision["rule_id"] == "summarize-internal"
    assert {k: v["provenance"] for k, v in decision["attributes"].items()}["data_class"] == (
        "supplied"
    )

    # The migration is configuration: these are the only keys that differ.
    changed = {k for k in direct.keys() | routed.keys() if direct.get(k) != routed.get(k)}
    assert changed == {"base_url", "api_key_env", "model", "default_headers", "max_retries"}


@pytest.mark.requirement("DX-CONFIG-MIGRATION")
def test_the_sample_app_has_no_router_specific_code():
    """The app knows nothing about routing: no router import, no routing header names."""
    source = (APP_DIR / "app.py").read_text()
    tree = ast.parse(source)
    imported = {
        n.module if isinstance(n, ast.ImportFrom) else a.name
        for n in ast.walk(tree)
        if isinstance(n, ast.Import | ast.ImportFrom)
        for a in getattr(n, "names", [])
    }
    assert not any(str(name).startswith("model_router") for name in imported)
    assert "X-Route" not in source.split('"""', 2)[-1]  # outside the docstring


@pytest.mark.requirement("DX-CONFIG-MIGRATION", "ERR-BODY")
def test_a_stock_sdk_surfaces_the_reason_code_and_does_not_retry_a_budget_refusal(
    tmp_path, monkeypatch
):
    """Section 10.3: 402 is not retryable, and the reason code reaches the SDK exception."""
    policy = yaml.safe_load((ROOT / "examples/local/policy.yaml").read_text())
    policy["tenants"][0]["budgets"][0]["limit"] = 0.000001
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(policy))
    router, settings = router_client(tmp_path, monkeypatch, MR_POLICY=str(path))
    router.base_url = "http://127.0.0.1:8080"
    app = sample_app()
    config = app.load_config(APP_DIR / "config.router.yaml")
    with pytest.raises(openai.APIStatusError) as caught:
        app.summarize(TICKET, config, http_client=router)
    assert caught.value.status_code == 402
    assert caught.value.body["code"] == "E_BUDGET"
    decisions = [
        json.loads(x)
        for x in Path(settings["MR_EVIDENCE"]).read_text().splitlines()
        if '"decision"' in x
    ]
    assert len(decisions) == 1  # max_retries 1, and the SDK did not retry a 402
