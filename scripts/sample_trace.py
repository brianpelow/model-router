"""Print one OTLP/JSON trace from the local gateway, for conformance checking in CI.

Runs a routed request with a fallback through the gateway in process, with the fake
provider, and prints the trace the router would export (framework section 5.2).
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from model_router.local import build, issue_key
from model_router.server import create_app
from model_router.telemetry import resource_spans

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="sample-trace-"))
    env = {
        "MR_POLICY": str(ROOT / "examples/local/policy.yaml"),
        "MR_CATALOG": str(ROOT / "examples/local/catalog.yaml"),
        "MR_KEYS": str(work / "keys.yaml"),
        "MR_EVIDENCE": str(work / "evidence.jsonl"),
        "MR_FAKE_SCRIPT": str(ROOT / "examples/local/faults.yaml"),
    }
    from datetime import UTC, datetime

    key = issue_key(env["MR_KEYS"], "tenant", "t-demo", 1, datetime.now(UTC))
    collected = []
    local = build(env, alarm=lambda a: None, telemetry=collected.append, sleep=lambda s: None)
    client = TestClient(create_app(local.router, local.keys))
    headers = {
        "Authorization": f"Bearer {key}",
        "X-Route-Task": "code",
        "X-Route-Data-Class": "internal",
        "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
    }
    body = {"messages": [{"role": "user", "content": "Hello"}], "max_tokens": 64}
    response = client.post("/v1/chat/completions", json=body, headers=headers)
    if response.status_code != 200 or not collected:
        print(f"request failed: {response.status_code} {response.text}", file=sys.stderr)
        return 1
    print(json.dumps(resource_spans(collected), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
