"""Replay: rerun a recorded decision and confirm it matches. Pure.

Framework sections 3.4 and 6.1. Replay fidelity is an invariant: any mismatch is
a defect. The caller supplies the policy and catalog documents, and replay
refuses to proceed if their hashes differ from the ones the record names.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .engine import decide
from .evidence import doc_hash, record_hash
from .model import (
    Catalog,
    Downgrade,
    Policy,
    Request,
    SessionPin,
    Snapshot,
    parse_instant,
)

COMPARED = (
    "tenant",
    "mode",
    "attributes",
    "rule_id",
    "eliminated",
    "ranked",
    "pin",
    "hint",
    "affinity_broken",
    "downgraded",
    "delegated_selection",
    "refusal",
)


@dataclass(frozen=True)
class ReplayResult:
    decision_id: str
    matched: bool
    differences: tuple[str, ...]


def inputs_from_record(record: dict) -> tuple[Request, Snapshot]:
    r = record["request"]
    s = record["state_snapshot"]
    pin = s.get("session_pin")
    dg = s.get("downgrade")
    request = Request(
        tenant=record["tenant"],
        headers=dict(r["headers"]),
        estimated_input_tokens=r["estimated_input_tokens"],
        max_tokens=r["max_tokens"],
        model_hint=r["model_hint"],
        attester=r["attester"],
        capabilities=frozenset(r.get("capabilities", ())),
    )
    snapshot = Snapshot(
        clock=parse_instant(s["clock"]),
        budget_remaining=(math.inf if s["budget_remaining"] is None else s["budget_remaining"]),
        breakers_open=frozenset(s["breakers_open"]),
        session_pin=SessionPin(pin["model"], parse_instant(pin["last_used"])) if pin else None,
        blocked_models=frozenset(s.get("blocked_models", ())),
        disabled_tenants=frozenset(s.get("disabled_tenants", ())),
        downgrade=Downgrade(dg["rule_id"], dg["overage_remaining"]) if dg else None,
        fail_open=bool(s.get("fail_open", False)),
    )
    return request, snapshot


def _view(decision) -> dict:
    return {
        "tenant": decision.tenant,
        "mode": decision.mode,
        "attributes": {
            name: {"value": value, "provenance": prov}
            | ({"attester": decision.attesters[name]} if name in decision.attesters else {})
            for name, (value, prov) in decision.attributes.items()
        },
        "rule_id": decision.rule_id,
        "eliminated": [{"model": e.model, "code": e.code} for e in decision.eliminated],
        "ranked": list(decision.ranked),
        "pin": decision.pin,
        "hint": decision.hint,
        "affinity_broken": decision.affinity_broken,
        "downgraded": decision.downgraded,
        "delegated_selection": decision.delegated_selection,
        "refusal": (
            {"status": decision.refusal.status, "code": decision.refusal.code}
            if decision.refusal
            else None
        ),
    }


def replay(record: dict, policy_doc: dict, catalog_doc: dict) -> ReplayResult:
    if record.get("record_type") != "decision":
        raise ValueError("replay takes decision records")
    if doc_hash(policy_doc) != record["policy_sha256"]:
        raise ValueError("policy does not match the hash in the record")
    if doc_hash(catalog_doc) != record["catalog_sha256"]:
        raise ValueError("catalog does not match the hash in the record")
    request, snapshot = inputs_from_record(record)
    decision = decide(
        request, Policy.from_dict(policy_doc), Catalog.from_dict(catalog_doc), snapshot
    )
    now = _view(decision)
    diffs: list[str] = []
    if record.get("record_sha256") != record_hash(record):
        diffs.append("record_sha256: the record does not match its own hash")
    # Runtime refusals replace a decision the engine would have dispatched: a hold that lost
    # a race (ADR 0013, item 4) or a rate limit (ADR 0014). The record must show the
    # engine's decision with the refusal the pipeline returned instead.
    conflict = bool(record.get("reservation_conflict"))
    limited = bool(record.get("rate_limited"))
    if conflict and decision.refusal is not None:
        diffs.append("reservation_conflict: recorded, but the replayed decision refuses")
    if conflict:
        now["refusal"] = {"status": 402, "code": "E_BUDGET"}
    elif limited and (
        decision.refusal is None or (decision.mode == "observe" and decision.refusal.status != 400)
    ):
        # Observe mode dispatches through any refusal but a 400, so a rate limit can
        # replace one there too (ADR 0015, item 8).
        now["refusal"] = {"status": 429, "code": "E_RATE_LIMITED"}
    diffs += [
        f"{key}: recorded {record.get(key)!r}, replayed {now[key]!r}"
        for key in COMPARED
        if record.get(key, False if key == "downgraded" else None) != now[key]
    ]
    reservation = record.get("reservation")
    # Observe mode and fail-open reserve nothing (P9, section 6.3).
    unreserved = decision.mode == "observe" or snapshot.fail_open
    expects_hold = decision.refusal is None and not conflict and not limited and not unreserved
    if expects_hold and reservation is None:
        diffs.append("reservation: missing, but the replayed decision dispatches")
    elif not expects_hold and reservation is not None:
        diffs.append("reservation: present, but the replayed decision does not dispatch")
    elif reservation is not None and abs(reservation["hold"] - decision.hold) > 1e-9:
        diffs.append(f"hold: recorded {reservation['hold']}, replayed {decision.hold}")
    return ReplayResult(record["decision_id"], not diffs, tuple(diffs))
