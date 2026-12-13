"""`router` command line: lint, diff, explain and test.

This is the I/O layer. It reads files and the clock, then hands parsed data to the
pure engine, meter and lint modules.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, date, datetime
from importlib import resources
from pathlib import Path

import yaml

from .engine import decide
from .explain import explain
from .lint import ERROR, classify_change, lint
from .model import Catalog, Policy, Request, SessionPin, Snapshot, parse_instant


class _NoDatesLoader(yaml.SafeLoader):
    """Keep dates as strings so schema validation sees what the file says."""


_NoDatesLoader.yaml_implicit_resolvers = {
    k: [(t, r) for t, r in v if t != "tag:yaml.org,2002:timestamp"]
    for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def load_doc(path: str | Path):
    return yaml.load(Path(path).read_text(encoding="utf-8"), Loader=_NoDatesLoader)


def load_schema(name: str) -> dict:
    packaged = resources.files("model_router").joinpath("schemas", name)
    if packaged.is_file():
        return json.loads(packaged.read_text(encoding="utf-8"))
    repo = Path(__file__).resolve().parents[2] / "schema" / name
    return json.loads(repo.read_text(encoding="utf-8"))


def _today(arg: str | None) -> date:
    return date.fromisoformat(arg) if arg else datetime.now(UTC).date()


def cmd_lint(args) -> int:
    findings = lint(
        load_doc(args.policy),
        load_doc(args.catalog),
        _today(args.today),
        load_schema("policy.schema.json"),
        load_schema("catalog.schema.json"),
    )
    for finding in findings:
        print(finding)
    errors = sum(1 for x in findings if x.severity == ERROR)
    print(f"{errors} error(s), {len(findings) - errors} warning(s)")
    return 1 if errors else 0


def cmd_diff(args) -> int:
    kind, changes = classify_change(
        load_doc(args.old_policy),
        load_doc(args.old_catalog),
        load_doc(args.policy),
        load_doc(args.catalog),
    )
    for c in changes:
        print(f"{c.kind:16} {c.where}: {c.what}")
    print(f"classification: {kind}")
    return 0


def _snapshot(args) -> Snapshot:
    clock = parse_instant(args.clock) if args.clock else datetime.now(UTC)
    pin = None
    if args.pin:
        model, _, last = args.pin.partition("@")
        pin = SessionPin(model, parse_instant(last) if last else clock)
    return Snapshot(
        clock=clock,
        budget_remaining=args.budget,
        breakers_open=frozenset(args.breaker or ()),
        session_pin=pin,
    )


def cmd_explain(args) -> int:
    headers = {"X-Route-Task": args.task} if args.task else {}
    if args.data_class:
        headers["X-Route-Data-Class"] = args.data_class
    if args.session:
        headers["X-Route-Session"] = args.session
    for pair in args.attr or ():
        key, _, value = pair.partition("=")
        headers[f"X-Route-Attr-{key}"] = value
    request = Request(
        tenant=args.tenant,
        headers=headers,
        estimated_input_tokens=args.input_tokens,
        max_tokens=args.max_tokens,
        model_hint=args.hint,
    )
    policy = Policy.from_dict(load_doc(args.policy))
    catalog = Catalog.from_dict(load_doc(args.catalog))
    print(explain(decide(request, policy, catalog, _snapshot(args))))
    return 0


def run_expectations(policy: Policy, catalog: Catalog, doc: dict) -> list[str]:
    """Run expectation fixtures. Each states a request and the decision it must produce."""
    failures = []
    defaults = doc.get("defaults", {}).get("state", {})
    for fx in doc["fixtures"]:
        r = fx["request"]
        s = {**defaults, **fx.get("state", {})}
        pin = s.get("session_pin")
        request = Request(
            tenant=r["tenant"],
            headers=dict(r["headers"]),
            estimated_input_tokens=r["estimated_input_tokens"],
            max_tokens=r.get("max_tokens"),
            model_hint=r.get("model_hint"),
        )
        snapshot = Snapshot(
            clock=parse_instant(s["clock"]),
            budget_remaining=float(s["budget_remaining"]),
            breakers_open=frozenset(s.get("breakers_open") or ()),
            session_pin=SessionPin(pin["model"], parse_instant(pin["last_used"])) if pin else None,
        )
        d = decide(request, policy, catalog, snapshot)
        exp = fx["expect"]
        got = {
            "rule_id": d.rule_id,
            "ranked": list(d.ranked),
            "eliminated": [{"model": e.model, "code": e.code} for e in d.eliminated],
            "refusal": (
                {"status": d.refusal.status, "code": d.refusal.code} if d.refusal else None
            ),
        }
        for key in ("rule_id", "ranked", "eliminated", "refusal"):
            if key in exp and exp[key] != got[key]:
                failures.append(f"{fx['id']}: {key} expected {exp[key]!r}, got {got[key]!r}")
    return failures


def cmd_test(args) -> int:
    policy = Policy.from_dict(load_doc(args.policy))
    catalog = Catalog.from_dict(load_doc(args.catalog))
    doc = load_doc(args.fixtures)
    failures = run_expectations(policy, catalog, doc)
    for line in failures:
        print(f"FAIL {line}")
    print(f"{len(doc['fixtures']) - len(failures)} of {len(doc['fixtures'])} expectations passed")
    return 1 if failures else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="router", description="Deterministic model routing tools.")
    sub = p.add_subparsers(dest="command", required=True)

    def config(sp):
        sp.add_argument("--policy", required=True)
        sp.add_argument("--catalog", required=True)

    sp = sub.add_parser("lint", help="Check a policy and catalog.")
    config(sp)
    sp.add_argument("--today", help="Date to check staleness against (default: today, UTC).")
    sp.set_defaults(func=cmd_lint)

    sp = sub.add_parser("diff", help="Classify a policy or catalog change for review.")
    config(sp)
    sp.add_argument("--old-policy", required=True)
    sp.add_argument("--old-catalog", required=True)
    sp.set_defaults(func=cmd_diff)

    sp = sub.add_parser("explain", help="Show how a request would route, without dispatching.")
    config(sp)
    sp.add_argument("--tenant", required=True)
    sp.add_argument("--task")
    sp.add_argument("--data-class")
    sp.add_argument("--session")
    sp.add_argument("--attr", action="append", help="name=value, repeatable")
    sp.add_argument("--input-tokens", type=int, required=True)
    sp.add_argument("--max-tokens", type=int)
    sp.add_argument("--hint")
    sp.add_argument("--budget", type=float, default=float("inf"))
    sp.add_argument("--breaker", action="append", help="model id with an open breaker")
    sp.add_argument("--pin", help="model[@RFC3339 last used]")
    sp.add_argument("--clock", help="RFC 3339 instant (default: now, UTC)")
    sp.set_defaults(func=cmd_explain)

    sp = sub.add_parser("test", help="Run expectation fixtures against a policy and catalog.")
    config(sp)
    sp.add_argument("fixtures")
    sp.set_defaults(func=cmd_test)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
