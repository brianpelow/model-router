# ADR 0010: Clarifications found while writing the golden fixtures

- Status: Accepted with framework v1.1
- Date: 2026-12-13
- Framework: v1.1

## Context

Batch 1 wrote the golden decision fixtures from the framework before any engine code existed. Writing exact expected decisions, and an independent review of them, exposed fifteen places where the v1.0 text allowed more than one reading. An engine built against an ambiguous spec would encode one reading silently, and the fixtures would then be written to match the engine, which is the failure spec-first fixtures exist to prevent.

## Decision

Resolve each ambiguity explicitly, below, and fold the resolutions into the framework as v1.1. The golden fixtures follow these resolutions, and the batch 2 engine must reproduce them.

## Alternatives considered

Leaving the choices to the engine implementation was rejected for the reason above. Deferring them to batch 2 was rejected because the fixtures could not be written without them.

## Consequences

Gain: The fixtures are unambiguous, and every resolution is recorded with its reason.

Cost: Two refusal codes are added (`E_ENTITLEMENT`, `E_UNDECLARED_ATTRIBUTE`), and required capabilities move from a rule's match to its constraints.


## Clarifications

Each item resolves a point where the v1.0 text allowed two readings. None changes a principle.

1. **Data class order.** `defaults.data_classes` lists classes from least to most sensitive. "Above" and "most restrictive" use that order. A tenant without `max_data_class` uses `defaults.default_data_class`. Otherwise P8 governs: a missing class defaults to the tenant's `max_data_class`.
2. **Entitlement violations are refused, not capped.** A data class above the tenant's `max_data_class`, or a task type outside its `task_types`, is refused with 400 and the new code `E_ENTITLEMENT`. Capping a data class downward would send data to models approved for a lower class. An attested attribute from a caller without an attester credential is refused the same way. An undeclared custom attribute is refused with 400 and the new code `E_UNDECLARED_ATTRIBUTE`. The `capped` provenance applies to `max_tokens`.
3. **Worst-case output tokens.** For each model: the minimum of the request's `max_tokens` (or the policy `max_output_tokens` when absent), the policy `max_output_tokens`, and the model's `max_output_tokens`. The context check is input tokens plus this value. A model whose own output limit is below the request's is therefore costed at its own limit, which can make it look cheaper. That is correct, because it cannot produce more, and callers who need longer output should set a rule constraint.
4. **Worst-case cost.** Input tokens at the uncached input rate plus worst-case output tokens at the output rate. It drives `E_COST_CEILING`, `E_BUDGET` and the hold.
5. **Required capabilities are a rule constraint.** `constraints.capabilities_required` names them, and `E_CAPABILITY` removes candidates that lack any. They are no longer a match condition.
6. **Residency.** A model passes when every zone in its `residency` list is within the tenant's `residency`.
7. **Tier direction.** Quality tier 5 is highest. `unevaluated` ranks below tier 1 and fails any `min_quality_tier`. Latency tier 1 is fastest.
8. **Strategy keys.** `ordered` keeps candidate order. `cheapest_eligible` sorts by worst-case cost, ascending. `lowest_latency_eligible` sorts by latency tier, ascending. `highest_quality_within_cost` sorts by quality tier, descending, after the cost ceiling has filtered. Every strategy then breaks ties on catalog id. An eligible session pin ranks first under every strategy.
9. **Model hints.** A hint applies only under `ordered` and only when no session pin applies. Under other strategies it is ignored and reported as `ignored_strategy`.
10. **Session pin expiry.** A pin has expired when the snapshot clock minus the pin's `last_used` exceeds `defaults.session_idle_seconds`.
11. **Refusal status when nothing survives.** If no candidate passes the policy filters (`E_STATUS` through `E_QUALITY_FLOOR`), refuse with 422 `E_NO_ELIGIBLE`. If candidates pass them but every one then fails only on `E_BUDGET`, refuse with 402 `E_BUDGET`. Otherwise, when runtime state removed them (open breakers, alone or mixed with budget), refuse with 503 `E_ALL_UNAVAILABLE`, which is retryable.
12. **Eliminations are listed in candidate order**, each with the first code it fails in filter order.
13. **A pin outside the matched rule** is dropped as broken (`affinity_broken: true`) and never readmitted. It carries no elimination, because it was never a candidate.
14. **`affinity: none`** means pins are neither read nor written for that rule.
15. **Limits are inclusive.** Cost equal to a ceiling or balance passes, and input plus worst-case output equal to the context window passes. A pin expires only when its idle time exceeds the limit.

## Review

An independent reviewer derived every fixture by hand from the framework and matched all 32 original fixtures exactly. Items 13 to 15 and fixtures GF-33 to GF-37 come from gaps that review named.

These gaps stay open for batch 2, which adds the fixtures as the engine needs them: a `deprecated` model staying eligible, `retire_after` equal to the clock date, a model whose output limit is below the policy cap, long-context price bands, rules matching on data class, tenant, token range or attributes, shadowed rules, the accepted path for an attested attribute, cost and quality ties, budget downgrade, observe-mode tenants, kill-switch blocks and boundary equality on cost, balance and context.
