"""`router` command line: configuration checks, evidence tools and the local gateway.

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

from .cost_export import export_rows
from .engine import decide
from .evidence import latest_outcomes, missing_outcomes, verify_chain
from .explain import explain
from .lint import ERROR, classify_change, lint
from .model import Catalog, Policy, Request, SessionPin, Snapshot, parse_instant
from .replay import replay
from .simulate import TokenFactors, block_provider, simulate
from .telemetry import request_result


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


class RecordFileError(ValueError):
    """A line of an evidence file is not a JSON record. Names the file and the line."""


def load_records(path: str | Path) -> list[dict]:
    records = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except ValueError as exc:
            raise RecordFileError(f"{path}:{number}: not a JSON record ({exc})") from exc
    return records


def cmd_verify(args) -> int:
    records = load_records(args.records)
    manifests = [json.loads(Path(m).read_text()) for m in args.manifest or ()]
    problems = verify_chain(records, manifests)
    for p in problems:
        print(f"PROBLEM sequence {p.sequence}: {p.problem}")
    missing = missing_outcomes(records)
    for decision_id in missing:
        print(f"NO OUTCOME {decision_id}: reserved budget but has no outcome record")
    print(f"{len(records)} records, {len(problems)} problem(s), {len(missing)} without outcome")
    return 1 if problems else 0


def cmd_replay(args) -> int:
    policy_doc, catalog_doc = load_doc(args.policy), load_doc(args.catalog)
    decisions = [r for r in load_records(args.records) if r.get("record_type") == "decision"]
    mismatched = 0
    for record in decisions:
        result = replay(record, policy_doc, catalog_doc)
        if not result.matched:
            mismatched += 1
            print(f"MISMATCH {result.decision_id}")
            for d in result.differences:
                print(f"  {d}")
    print(f"{len(decisions) - mismatched} of {len(decisions)} decisions replayed exactly")
    return 1 if mismatched else 0


def _factors(text: str | None) -> TokenFactors:
    if not text:
        return TokenFactors()
    low, _, high = text.partition(":")
    return TokenFactors(float(low), float(high))


def cmd_simulate(args) -> int:
    records = load_records(args.records)
    decisions = [r for r in records if r.get("record_type") == "decision"]
    outcomes = latest_outcomes(records)
    catalog_doc = load_doc(args.catalog)
    if args.block_provider:
        catalog_doc = block_provider(catalog_doc, args.block_provider)
    report = simulate(
        decisions,
        outcomes,
        Catalog.from_dict(load_doc(args.old_catalog or args.catalog)),
        Policy.from_dict(load_doc(args.policy)),
        Catalog.from_dict(catalog_doc),
        _factors(args.token_factor),
    )
    for change in report.changed:
        print(f"CHANGED {change.decision_id}: {change.before} -> {change.after}")
    for decision_id in report.newly_refused:
        print(f"UNSERVABLE {decision_id}: served before, refused under this configuration")
    print(f"requests: {report.requests}, changed: {len(report.changed)}, "
          f"newly unservable: {len(report.newly_refused)}")  # fmt: skip
    print(f"actual cost: {report.actual_cost:.6f}")
    print(
        f"counterfactual cost: {report.counterfactual_low:.6f} to "
        f"{report.counterfactual_high:.6f} (token conversion range applied across families)"
    )
    print(report.caveat)
    return 0


def cmd_export_cost(args) -> int:
    records = load_records(args.records)
    rows = export_rows(
        [r for r in records if r.get("record_type") == "decision"],
        [r for r in records if r.get("record_type") == "outcome"],
        Catalog.from_dict(load_doc(args.catalog)),
        tuple(args.attribution or ()),
    )
    for row in rows:
        print(json.dumps(row, sort_keys=True))
    return 0


def _decision_rows(records: list[dict], tenant: str | None) -> list[dict]:
    outcomes = latest_outcomes(records)
    rows = []
    for r in records:
        if r.get("record_type") != "decision" or (tenant and r.get("tenant") != tenant):
            continue
        o = outcomes.get(r["decision_id"])
        status, code, would = request_result(r, o)
        o = o or {}
        rows.append(
            {
                "decision_id": r["decision_id"],
                "timestamp": r["timestamp"],
                "tenant": r["tenant"],
                "mode": r["mode"],
                "rule_id": r["rule_id"],
                "served_by": o.get("served_by"),
                "observe_dispatch": r.get("observe_dispatch"),
                "status": status,
                "code": code,
                "would_refuse": would,
                "cost": (o.get("cost") or {}).get("actual"),
                "attributes": {k: v["provenance"] for k, v in r["attributes"].items()},
            }
        )
    return rows


def header_rates(rows: list[dict]) -> dict:
    """Share of decisions where each attribute was supplied, defaulted or capped.

    This is the number the R2 gate reads from observe-mode records (section 13.1): whether
    callers set the task and data-class headers, or the router had to default them.
    """
    totals: dict[str, dict[str, int]] = {}
    for row in rows:
        for name, provenance in row["attributes"].items():
            counts = totals.setdefault(name, {"supplied": 0, "defaulted": 0, "capped": 0})
            counts[provenance] = counts.get(provenance, 0) + 1
    rates = {}
    for name, counts in sorted(totals.items()):
        n = sum(counts.values())
        rates[name] = {"n": n, **{k: round(v / n, 4) for k, v in counts.items()}}
    return rates


def _count(values) -> dict[str, int]:
    counts: dict[str, int] = {}
    for v in values:
        counts[v] = counts.get(v, 0) + 1
    return dict(sorted(counts.items()))


def cmd_records(args) -> int:
    rows = _decision_rows(load_records(args.records), args.tenant)
    if args.mode:
        rows = [r for r in rows if r["mode"] == args.mode]
    if args.summary:
        codes: dict[str, int] = {}
        for row in rows:
            key = row["code"] or ("served" if row["served_by"] else "no outcome")
            codes[key] = codes.get(key, 0) + 1
        summary = {
            "decisions": len(rows),
            "spend": round(sum(r["cost"] or 0 for r in rows), 6),
            "by_result": dict(sorted(codes.items())),
            # Observe mode: what enforcement would have refused, by code (section 5.7).
            "would_refuse": _count(r["would_refuse"] for r in rows if r["would_refuse"]),
            "attribute_provenance": header_rates(rows),
        }
        print(json.dumps(summary, indent=2))
        return 0
    if args.json:
        for row in rows:
            print(json.dumps(row, sort_keys=True))
        return 0
    for row in rows:
        served = row["served_by"] or row["observe_dispatch"] or "-"
        result = row["code"] or row["status"] or "-"
        cost = f"{row['cost']:.6f}" if row["cost"] is not None else "-"
        print(f"{row['timestamp']}  {row['decision_id']}  {row['tenant']:<12} "
              f"{row['rule_id'] or '-':<20} {served:<20} {result!s:<16} {cost}")  # fmt: skip
    print(f"{len(rows)} decision(s)")
    return 0


def cmd_keys_issue(args) -> int:
    from .local import issue_key

    key = issue_key(args.keys, args.kind, args.principal, args.days, datetime.now(UTC))
    print(key)
    print(f"Stored only its hash in {args.keys}. This is the only time the key is shown.",
          file=sys.stderr)  # fmt: skip
    return 0


def cmd_serve(args) -> int:
    try:
        from .server import serve
    except ImportError:
        print("router serve needs the server extra: uv sync --extra server", file=sys.stderr)
        return 2
    serve(args.host, args.port, args.log_level)
    return 0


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

    sp = sub.add_parser("verify", help="Verify an evidence chain, optionally against manifests.")
    sp.add_argument("records")
    sp.add_argument("--manifest", action="append")
    sp.set_defaults(func=cmd_verify)

    sp = sub.add_parser("replay", help="Replay recorded decisions and confirm they match.")
    config(sp)
    sp.add_argument("records")
    sp.set_defaults(func=cmd_replay)

    sp = sub.add_parser("simulate", help="Re-decide recorded requests under a new configuration.")
    config(sp)
    sp.add_argument("records")
    sp.add_argument("--old-catalog", help="Catalog the records were made with (for families).")
    sp.add_argument("--block-provider", help="Block every model from this provider.")
    sp.add_argument("--token-factor", help="low:high conversion across families (0.8:1.25).")
    sp.set_defaults(func=cmd_simulate)

    sp = sub.add_parser("export-cost", help="Daily cost rows aligned to FOCUS 1.5.")
    sp.add_argument("--catalog", required=True)
    sp.add_argument("records")
    sp.add_argument("--attribution", action="append", help="attribute name, repeatable")
    sp.set_defaults(func=cmd_export_cost)

    sp = sub.add_parser("records", help="A tenant's own decisions, spend and header rates.")
    sp.add_argument("records")
    sp.add_argument("--tenant")
    sp.add_argument("--mode", choices=["enforce", "observe"])
    sp.add_argument("--summary", action="store_true", help="Counts, spend and header rates.")
    sp.add_argument("--json", action="store_true", help="One JSON object per decision.")
    sp.set_defaults(func=cmd_records)

    sp = sub.add_parser("keys", help="Manage the local gateway's API keys.")
    keys = sp.add_subparsers(dest="keys_command", required=True)
    kp = keys.add_parser("issue", help="Issue a key. Prints it once and stores only its hash.")
    kp.add_argument("--keys", default=".router/keys.yaml")
    kp.add_argument("--kind", choices=["tenant", "attester"], default="tenant")
    kp.add_argument("principal", help="Tenant id, or attester id with --kind attester.")
    kp.add_argument("--days", type=int, default=90)
    kp.set_defaults(func=cmd_keys_issue)

    sp = sub.add_parser("serve", help="Run the local gateway (needs the server extra).")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8080)
    sp.add_argument("--log-level", default="info")
    sp.set_defaults(func=cmd_serve)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except RecordFileError as exc:
        print(f"router: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
