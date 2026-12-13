"""Counterfactual simulation of a candidate policy or catalog. Pure.

Framework sections 4.5 and 9.4. Simulation replays the routing inputs of historical
decision records against a candidate configuration, reports every request whose rule,
ranking or refusal would change, and estimates the cost change as a low and high
range. It makes no savings claim and cannot measure quality, and says so.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .engine import decide
from .model import Catalog, Policy
from .replay import inputs_from_record

QUALITY_CAVEAT = (
    "Quality impact is outside what the router can measure. Evaluate any change on your "
    "own traffic before deploying it."
)


@dataclass(frozen=True)
class TokenFactors:
    """Token conversion when a request moves between tokenizer families (ADR 0012)."""

    low: float = 0.8
    high: float = 1.25
    by_pair: dict[tuple[str, str], tuple[float, float]] = field(default_factory=dict)

    def between(self, old_family: str | None, new_family: str | None) -> tuple[float, float]:
        if old_family is not None and old_family == new_family:
            return 1.0, 1.0
        return self.by_pair.get((old_family, new_family), (self.low, self.high))


@dataclass
class Change:
    decision_id: str
    before: dict
    after: dict


@dataclass
class SimulationReport:
    requests: int = 0
    changed: list[Change] = field(default_factory=list)
    newly_refused: list[str] = field(default_factory=list)
    actual_cost: float = 0.0
    counterfactual_low: float = 0.0
    counterfactual_high: float = 0.0
    caveat: str = QUALITY_CAVEAT


def _family(catalog: Catalog, model_id: str | None) -> str | None:
    model = catalog.models.get(model_id) if model_id else None
    return model.family if model else None


def _cost_at(catalog: Catalog, model_id: str, input_tokens: float, output_tokens: float) -> float:
    model = catalog.models[model_id]
    input_rate, output_rate = model.price.rates_for(int(input_tokens))
    return (input_tokens * input_rate + output_tokens * output_rate) / 1e6


def block_provider(catalog_doc: dict, provider: str) -> dict:
    """A copy of the catalog with every model from one provider blocked (exit planning)."""
    out = {**catalog_doc, "models": []}
    for m in catalog_doc["models"]:
        out["models"].append({**m, "status": "blocked"} if m["provider"] == provider else m)
    return out


def simulate(
    decisions: list[dict],
    outcomes: dict[str, dict],
    old_catalog: Catalog,
    policy: Policy,
    catalog: Catalog,
    factors: TokenFactors = TokenFactors(),
) -> SimulationReport:
    """Re-decide each recorded request under the candidate configuration.

    `outcomes` maps decision_id to its outcome record, for actual usage and cost.
    A request served before and refused now contributes no counterfactual cost and is
    listed in newly_refused.
    """
    report = SimulationReport()
    for record in decisions:
        report.requests += 1
        request, snapshot = inputs_from_record(record)
        now = decide(request, policy, catalog, snapshot)
        before = {
            "rule_id": record["rule_id"],
            "first": record["ranked"][0] if record["ranked"] else None,
            "refusal": record["refusal"],
        }
        after = {
            "rule_id": now.rule_id,
            "first": now.ranked[0] if now.ranked else None,
            "refusal": (
                {"status": now.refusal.status, "code": now.refusal.code} if now.refusal else None
            ),
        }
        if before != after:
            report.changed.append(Change(record["decision_id"], before, after))

        outcome = outcomes.get(record["decision_id"])
        if not outcome:
            continue
        actual = outcome["cost"]["actual"]
        report.actual_cost += actual
        if not outcome.get("served_by"):
            # Billed but never served (every attempt failed, or a synthesized outcome). There
            # is no usage to re-price, so the cost carries over unless the request would now
            # be refused before dispatch.
            if after["first"] is not None:
                report.counterfactual_low += actual
                report.counterfactual_high += actual
            continue
        if after["first"] is None:
            report.newly_refused.append(record["decision_id"])
            continue
        if list(now.ranked) == record["ranked"] and now.rule_id == record["rule_id"]:
            # Same decision, so the same dispatch, fallback included: it costs what it cost.
            report.counterfactual_low += outcome["cost"]["actual"]
            report.counterfactual_high += outcome["cost"]["actual"]
            continue
        served = outcome["served_by"]
        # Re-price only the tokens of the attempt that served. Failed attempts were made
        # under the old ranking and say nothing about the new one (ADR 0013, item 7).
        usage = next(
            (a["usage"] for a in outcome["attempts"] if a["outcome"] == "ok"), outcome["usage"]
        )
        if after["first"] == served:
            cost = _cost_at(catalog, served, usage["input_tokens"], usage["output_tokens"])
            report.counterfactual_low += cost
            report.counterfactual_high += cost
            continue
        low, high = factors.between(_family(old_catalog, served), _family(catalog, after["first"]))
        for factor, attr in ((low, "counterfactual_low"), (high, "counterfactual_high")):
            cost = _cost_at(
                catalog,
                after["first"],
                usage["input_tokens"] * factor,
                usage["output_tokens"] * factor,
            )
            setattr(report, attr, getattr(report, attr) + cost)
    return report
