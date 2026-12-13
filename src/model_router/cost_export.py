"""Daily cost export rows aligned to FOCUS 1.5. Pure.

Framework section 3.5 and docs/cost-export.md. One row per day, tenant, model and
attribution key. Failed attempts that billed are kept as fallback cost, so retry
spend stays visible.
"""

from __future__ import annotations

from collections import defaultdict

from .evidence import latest_outcomes
from .model import Catalog

UNATTRIBUTED = "unattributed"


def export_rows(
    decisions: list[dict],
    outcomes: list[dict],
    catalog: Catalog,
    attribution_keys: tuple[str, ...] = (),
) -> list[dict]:
    by_id = {d["decision_id"]: d for d in decisions}
    # One outcome per decision, so a true-up never double counts a synthesized charge.
    outcomes = list(latest_outcomes(outcomes).values())
    currency = next(iter(catalog.models.values())).price.currency
    totals: dict[tuple, dict] = defaultdict(
        lambda: {
            "requests": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "model_cost": 0.0,
            "fallback_cost": 0.0,
        }
    )
    for outcome in outcomes:
        decision = by_id.get(outcome["decision_id"])
        day = outcome["timestamp"][:10]
        if decision is None:
            # The decision is outside this export, for example decided before midnight and
            # settled after. The cost is still reported, as unattributed (ADR 0013, item 11).
            decision = {"tenant": UNATTRIBUTED, "request": {"headers": {}}}
        headers = {k.lower(): v for k, v in decision["request"]["headers"].items()}
        attribution = tuple(
            (key, headers.get(f"x-route-attr-{key}"))
            for key in attribution_keys
            if headers.get(f"x-route-attr-{key}") is not None
        )
        for attempt in outcome["attempts"]:
            key = (day, decision["tenant"], attempt["model"], attribution)
            row = totals[key]
            usage = attempt.get("usage") or {"input_tokens": 0, "output_tokens": 0}
            row["input_tokens"] += usage["input_tokens"]
            row["output_tokens"] += usage["output_tokens"]
            if attempt["outcome"] == "ok":
                row["requests"] += 1
                row["model_cost"] += attempt.get("cost", 0.0)
            else:
                row["fallback_cost"] += attempt.get("cost", 0.0)
        if outcome.get("synthesized"):
            # A synthesized outcome charged the full hold with no per-attempt cost.
            model = outcome["attempts"][0]["model"]
            totals[(day, decision["tenant"], model, attribution)]["fallback_cost"] += outcome[
                "cost"
            ]["actual"]

    rows = []
    for (day, tenant, model_id, attribution), t in sorted(totals.items()):
        model = catalog.models.get(model_id)
        row = {
            "schema_version": "1.0",
            "date": day,
            "tenant": tenant,
            "model_id": model_id,
            "requests": t["requests"],
            "input_tokens": t["input_tokens"],
            "output_tokens": t["output_tokens"],
            "model_cost": round(t["model_cost"], 10),
            "fallback_cost": round(t["fallback_cost"], 10),
            "currency": currency,
        }
        if model is not None:
            row["model_developer"] = model.provider
            if model.family:
                row["model_family"] = model.family
        if attribution:
            row["attribution"] = dict(attribution)
        rows.append(row)
    return rows
