"""Worst-case token and cost arithmetic. Pure functions only.

Framework section 4.1 step 3 and ADR 0010 items 3 and 4.
"""

from __future__ import annotations

from .model import Model


def capped_max_tokens(requested: int | None, policy_max: int) -> tuple[int, str]:
    """The request's output budget after defaults and the policy cap, with provenance."""
    if requested is None:
        return policy_max, "defaulted"
    if requested > policy_max:
        return policy_max, "capped"
    return requested, "supplied"


def worst_case_output(model: Model, max_tokens: int) -> int:
    """A model cannot produce more than its own limit, so that bounds the worst case."""
    return min(max_tokens, model.max_output_tokens)


def worst_case_cost(model: Model, input_tokens: int, max_tokens: int) -> float:
    """Input at the uncached rate plus worst-case output at the output rate, in currency units."""
    out = worst_case_output(model, max_tokens)
    return (input_tokens * model.price.input_per_mtok + out * model.price.output_per_mtok) / 1e6
