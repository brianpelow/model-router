"""Human-readable explanation of a decision. Pure: returns text, prints nothing.

Section 10.2. A policy author or engineer reads this to see exactly why a request
routed as it did, or why it was refused.
"""

from __future__ import annotations

from .engine import Decision


def explain(decision: Decision) -> str:
    lines = [f"tenant      {decision.tenant}"]
    for name, (value, provenance) in decision.attributes.items():
        lines.append(f"{name:<11} {value} ({provenance})")
    lines.append(f"rule        {decision.rule_id or '-'}")
    for e in decision.eliminated:
        cost = decision.worst_case.get(e.model)
        suffix = f"  worst case {cost:.6f}" if cost is not None else ""
        lines.append(f"eliminated  {e.model:<16} {e.code}{suffix}")
    for i, model in enumerate(decision.ranked, 1):
        lines.append(f"ranked {i:<4} {model:<16} worst case {decision.worst_case[model]:.6f}")
    if decision.pin != "none":
        broken = " (affinity broken)" if decision.affinity_broken else ""
        lines.append(f"pin         {decision.pin}{broken}")
    if decision.hint != "none":
        lines.append(f"hint        {decision.hint}")
    if decision.delegated_selection:
        lines.append("delegated   the first-ranked target is a prompt router")
    if decision.refusal:
        r = decision.refusal
        lines.append(f"refused     {r.status} {r.code}: {r.detail}")
    else:
        lines.append(f"hold        {decision.hold:.6f} ({decision.max_attempts} attempt(s))")
    return "\n".join(lines)
