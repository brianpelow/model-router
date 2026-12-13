"""Shared loaders. Tests make no network calls."""

from pathlib import Path

import pytest
import yaml

from model_router.model import Catalog, Policy, Request, SessionPin, Snapshot, parse_instant

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "tests" / "golden"


class NoDatesLoader(yaml.SafeLoader):
    """SafeLoader that keeps dates as strings, as JSON Schema expects."""


NoDatesLoader.yaml_implicit_resolvers = {
    k: [(t, r) for t, r in v if t != "tag:yaml.org,2002:timestamp"]
    for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def load_yaml(path: Path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=NoDatesLoader)


def golden_catalog() -> Catalog:
    return Catalog.from_dict(load_yaml(GOLDEN / "catalog.yaml"))


def golden_policy() -> Policy:
    return Policy.from_dict(load_yaml(GOLDEN / "policy.yaml"))


def fixture_inputs(fx: dict, defaults: dict) -> tuple[Request, Snapshot]:
    r = fx["request"]
    request = Request(
        tenant=r["tenant"],
        headers=dict(r["headers"]),
        estimated_input_tokens=r["estimated_input_tokens"],
        max_tokens=r.get("max_tokens"),
        model_hint=r.get("model_hint"),
    )
    s = {**defaults, **fx.get("state", {})}
    pin = s.get("session_pin")
    snapshot = Snapshot(
        clock=parse_instant(s["clock"]),
        budget_remaining=float(s["budget_remaining"]),
        breakers_open=frozenset(s.get("breakers_open") or ()),
        session_pin=SessionPin(pin["model"], parse_instant(pin["last_used"])) if pin else None,
    )
    return request, snapshot


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "requirement(*ids): requirement IDs from requirements/register.yaml"
    )


@pytest.fixture(scope="session")
def catalog() -> Catalog:
    return golden_catalog()


@pytest.fixture(scope="session")
def policy() -> Policy:
    return golden_policy()
