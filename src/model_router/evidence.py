"""Decision and outcome records, the hash chain, and chain verification.

Framework section 3.4. Everything here is pure: records are built from values
passed in, hashed with a canonical JSON encoding, and verified without reading
anything. Writing records to durable storage is the job of sinks.py.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any

from .engine import Decision
from .model import Request, Snapshot

SCHEMA_VERSION = "1.0"
GENESIS = "0" * 64


def canonical(obj: Any) -> bytes:
    """The one byte encoding that is hashed: sorted keys, no spaces, ASCII only."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def doc_hash(doc: Any) -> str:
    """Hash of a parsed policy or catalog, independent of formatting and key order."""
    return sha256(canonical(doc))


def record_hash(record: dict) -> str:
    return sha256(canonical({k: v for k, v in record.items() if k != "record_sha256"}))


def _instant(value) -> str:
    return value.isoformat().replace("+00:00", "Z")


def request_block(request: Request) -> dict:
    """The routing inputs of a request. Never content (P7, THR-CONTENT)."""
    return {
        "headers": {
            k: v for k, v in sorted(request.headers.items()) if k.lower().startswith("x-route-")
        },
        "estimated_input_tokens": request.estimated_input_tokens,
        "max_tokens": request.max_tokens,
        "model_hint": request.model_hint,
        "attester": request.attester,
        "capabilities": sorted(request.capabilities),
    }


def snapshot_block(snapshot: Snapshot) -> dict:
    pin = snapshot.session_pin
    dg = snapshot.downgrade
    return {
        "clock": _instant(snapshot.clock),
        # JSON has no infinity; a tenant with no budget is recorded as null (ADR 0013, item 13).
        "budget_remaining": (
            None if math.isinf(snapshot.budget_remaining) else snapshot.budget_remaining
        ),
        "breakers_open": sorted(snapshot.breakers_open),
        "blocked_models": sorted(snapshot.blocked_models),
        "disabled_tenants": sorted(snapshot.disabled_tenants),
        "session_pin": {"model": pin.model, "last_used": _instant(pin.last_used)} if pin else None,
        "downgrade": (
            {"rule_id": dg.rule_id, "overage_remaining": dg.overage_remaining} if dg else None
        ),
        "fail_open": snapshot.fail_open,
    }


@dataclass
class ChainWriter:
    """Assigns sequence numbers and chains hashes. One writer per task, one chain per epoch."""

    writer_id: str
    chain_epoch: int = 1
    sequence: int = 0
    head: str = GENESIS

    def seal(self, record: dict) -> dict:
        sealed = {
            **record,
            "writer_id": self.writer_id,
            "chain_epoch": self.chain_epoch,
            "sequence": self.sequence,
            "prev_record_sha256": self.head,
        }
        sealed["record_sha256"] = record_hash(sealed)
        return sealed

    def advance(self, sealed: dict) -> None:
        """Move the head only after the sealed record is durably written."""
        self.sequence = sealed["sequence"] + 1
        self.head = sealed["record_sha256"]

    def next_epoch(self) -> None:
        """Start a new epoch, for example after a sink failure or a restart. The new epoch's
        first record links to the old epoch's head, so an epoch cannot be removed or
        replaced without breaking the link (ADR 0013, item 8)."""
        self.chain_epoch += 1
        self.sequence = 0

    def manifest(self, timestamp: str) -> dict:
        """A chain-head anchor. Published to immutable storage, it detects truncation."""
        return {
            "writer_id": self.writer_id,
            "chain_epoch": self.chain_epoch,
            "last_sequence": self.sequence - 1,
            "head_sha256": self.head,
            "timestamp": timestamp,
        }


@dataclass(frozen=True)
class ConfigRef:
    policy_sha256: str
    catalog_sha256: str
    commit: str
    pull_request: str | None = None
    approvers: tuple[str, ...] = ()


def decision_record(
    decision: Decision,
    request: Request,
    snapshot: Snapshot,
    config: ConfigRef,
    decision_id: str,
    timestamp: str,
    trace_id: str,
    span_id: str,
    reservation: dict | None,
    reservation_conflict: bool = False,
    rate_limited: bool = False,
    observe_dispatch: str | None = None,
) -> dict:
    """Section 3.4. Written before dispatch, or as the only record of a refusal.

    `reservation_conflict` marks a request the engine would have dispatched but whose hold
    lost a race to a concurrent request between snapshot and reservation (ADR 0013, item 4).
    """
    provenance = {"commit": config.commit, "approvers": list(config.approvers)}
    if config.pull_request:
        provenance["pull_request"] = config.pull_request
    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": "decision",
        "decision_id": decision_id,
        "timestamp": timestamp,
        "tenant": decision.tenant,
        "mode": decision.mode,
        "request": request_block(request),
        "attributes": {
            name: {"value": value, "provenance": prov}
            | ({"attester": decision.attesters[name]} if name in decision.attesters else {})
            for name, (value, prov) in decision.attributes.items()
        },
        "policy_sha256": config.policy_sha256,
        "catalog_sha256": config.catalog_sha256,
        "config_provenance": provenance,
        "state_snapshot": snapshot_block(snapshot),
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
        "trace_id": trace_id,
        "span_id": span_id,
    }
    if reservation is not None:
        record["reservation"] = reservation
    if reservation_conflict:
        record["reservation_conflict"] = True
    if rate_limited:
        record["rate_limited"] = True
    if decision.mode == "observe":
        record["observe_dispatch"] = observe_dispatch
    return record


@dataclass
class Attempt:
    model: str
    outcome: str
    latency_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    provider_reported_model: str | None = None
    # False when the provider reported no usage and the attempt was charged its worst case.
    usage_reported: bool = True
    # Monotonic time the attempt started. Telemetry only: never recorded or compared.
    started: float | None = field(default=None, compare=False, repr=False)


@dataclass
class Settlement:
    reserved: float
    actual: float
    currency: str
    price_effective_date: str | None = None
    released: float = field(init=False)

    def __post_init__(self):
        self.released = max(self.reserved - self.actual, 0.0)


def outcome_record(
    decision_id: str,
    timestamp: str,
    attempts: list[Attempt],
    served_by: str | None,
    delegated_selection: bool,
    settlement: Settlement,
    pin_after: str | None,
    synthesized: bool = False,
    result: tuple[int, str] | None = None,
    price_stale: bool = False,
    streamed: bool = False,
) -> dict:
    """Section 3.4. Written after dispatch, linked by decision_id."""
    served = next((a for a in attempts if a.model == served_by and a.outcome == "ok"), None)
    mismatch = next((a for a in attempts if a.outcome == "model_mismatch"), None)
    reported = served or mismatch
    cost = {
        "reserved": settlement.reserved,
        "actual": settlement.actual,
        "released": settlement.released,
        "currency": settlement.currency,
    }
    if settlement.price_effective_date:
        cost["price_effective_date"] = settlement.price_effective_date
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "outcome",
        "decision_id": decision_id,
        "timestamp": timestamp,
        "attempts": [
            {
                "model": a.model,
                "outcome": a.outcome,
                "latency_ms": a.latency_ms,
                "usage": {"input_tokens": a.input_tokens, "output_tokens": a.output_tokens},
                "cost": a.cost,
            }
            for a in attempts
        ],
        "served_by": served_by,
        "provider_reported_model": reported.provider_reported_model if reported else None,
        "delegated_selection": delegated_selection,
        "usage": {
            "input_tokens": sum(a.input_tokens for a in attempts),
            "output_tokens": sum(a.output_tokens for a in attempts),
        },
        "cost": cost,
        "pin_after": pin_after,
        "synthesized": synthesized,
        "result": {"status": result[0], "code": result[1]} if result else None,
        "price_stale": price_stale,
        "usage_reported": all(a.usage_reported for a in attempts),
        "streamed": streamed,
    }


# ---------------------------------------------------------------- verification


@dataclass(frozen=True)
class ChainProblem:
    sequence: int | None
    problem: str


def latest_outcomes(records: list[dict]) -> dict[str, dict]:
    """The outcome that stands for each decision. A real outcome supersedes a synthesized one
    written by the expired-hold reconciler, whichever came first (ADR 0013, item 2)."""
    out: dict[str, dict] = {}
    for r in records:
        if r.get("record_type") != "outcome":
            continue
        current = out.get(r["decision_id"])
        if current is None or current.get("synthesized") or not r.get("synthesized"):
            out[r["decision_id"]] = r
    return out


CHAIN_FIELDS = (
    "record_type",
    "decision_id",
    "writer_id",
    "chain_epoch",
    "sequence",
    "prev_record_sha256",
    "record_sha256",
)


def missing_outcomes(records: list[dict]) -> list[str]:
    """Decision ids that reserved budget, and so may have dispatched, with no outcome record.

    A failed outcome write leaves the decision record standing. This is how the
    completeness check in section 8.4 finds those requests.
    """
    reported = {r.get("decision_id") for r in records if r.get("record_type") == "outcome"}
    return [
        r["decision_id"]
        for r in records
        if r.get("record_type") == "decision"
        and r.get("reservation")
        and r["decision_id"] not in reported
    ]


def verify_chain(records: list[dict], manifests: list[dict] = ()) -> list[ChainProblem]:
    """Check one writer's chain: hashes, links, sequence gaps, and anchoring manifests.

    Returns an empty list for an intact chain. A truncated tail is caught by a manifest
    whose anchored sequence or head hash no longer appears in the chain.
    """
    problems: list[ChainProblem] = []
    by_epoch: dict[tuple[str, int], list[dict]] = {}
    for r in records:
        missing = [k for k in CHAIN_FIELDS if k not in r]
        if missing:
            seq = r.get("sequence", -1)
            problems.append(ChainProblem(seq, f"malformed record: missing {', '.join(missing)}"))
            continue
        by_epoch.setdefault((r["writer_id"], r["chain_epoch"]), []).append(r)
    heads: dict[tuple[str, int], str] = {}
    epochs: dict[str, list[int]] = {}
    for writer, epoch in sorted(by_epoch):
        epochs.setdefault(writer, []).append(epoch)
    for (writer, epoch), chain in sorted(by_epoch.items()):
        chain = sorted(chain, key=lambda r: r["sequence"])
        seen = epochs[writer]
        if epoch == 1:
            prev = GENESIS
        elif epoch - 1 in seen:
            prev = heads[(writer, epoch - 1)]
        else:
            if epoch != seen[0]:
                problems.append(ChainProblem(0, f"epoch gap: epoch {epoch - 1} is missing"))
            prev = chain[0]["prev_record_sha256"]  # the window starts here; nothing to link
        expected = 0
        for r in chain:
            seq = r["sequence"]
            if seq != expected:
                kind = "duplicate sequence" if seq < expected else "sequence gap"
                problems.append(ChainProblem(seq, f"{kind}: expected {expected}"))
            if r["prev_record_sha256"] != prev:
                problems.append(ChainProblem(seq, "previous hash does not match"))
            if record_hash(r) != r["record_sha256"]:
                problems.append(ChainProblem(seq, "record hash does not match contents"))
            prev = r["record_sha256"]
            expected = seq + 1
        heads[(writer, epoch)] = prev
    if manifests:
        anchored = {(m["writer_id"], m["chain_epoch"]) for m in manifests}
        for writer, seen in epochs.items():
            for epoch in seen[:-1]:  # the newest epoch may not be anchored yet
                if (writer, epoch) not in anchored:
                    problems.append(ChainProblem(0, f"epoch {epoch} has no manifest"))
    for m in manifests:
        chain = by_epoch.get((m["writer_id"], m["chain_epoch"]), [])
        at = next((r for r in chain if r["sequence"] == m["last_sequence"]), None)
        if at is None:
            problems.append(ChainProblem(m["last_sequence"], "anchored record is missing"))
        elif at["record_sha256"] != m["head_sha256"]:
            problems.append(ChainProblem(m["last_sequence"], "anchored hash does not match"))
    return problems
