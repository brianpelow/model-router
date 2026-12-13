# ADR 0011: Decisions made while building the engine

- Status: Accepted with framework v1.2
- Date: 2026-12-13
- Framework: v1.2

## Context

Batch 2 built `decide()`, lint, lint diff, `explain` and `test` against framework v1.1 and ADR 0010. The engine reproduced all 37 golden fixtures, unedited, on its first run. Building it still met eight points the framework did not settle, mostly at the edges of request validation and change classification. AGENTS.md requires each one to be recorded rather than resolved silently in code.

## Decision

1. **Unknown tenant.** A request for a tenant the policy does not define is refused with 400 `E_ENTITLEMENT`.
2. **Header validation.** An `X-Route-*` header the contract does not define, a data class not in `defaults.data_classes`, or a custom attribute value outside its declared values is refused with 400 `E_BAD_HEADER`. An undeclared custom attribute stays `E_UNDECLARED_ATTRIBUTE`. Checks run in this order: header names and values, undeclared attributes, task entitlement, data class entitlement, attester credentials.
3. **Hints outside the rule.** A hint naming a model the matched rule does not list is ignored and reported as `ignored_unknown`, the same as a name the catalog does not know. The router never routes outside the matched rule. A hint equal to an honored pin is `applied`.
4. **Delegated selection.** The decision record marks `delegated_selection` when the first-ranked target is a prompt router. The outcome record marks it for the target that actually served.
5. **No matching rule.** If no rule matches, which lint prevents by requiring a catch-all, the request is refused with 422 `E_NO_ELIGIBLE` and no rule.
6. **Latency ceiling reserved.** Section 3.2 listed a latency ceiling among a rule's constraints, but Appendix B has no reason code for it. `max_latency_tier` is reserved: lint rejects it and the engine refuses to load a policy that uses it, until an ADR assigns a reason code and its place in the filter order.
7. **Change classification.** `router lint --diff` classifies by effect on eligibility. Anything that can admit a model to more requests is widening. That includes a lower price, a higher quality tier, a lower output limit (all three can pass cost or quality limits), a larger context window, an added candidate, and any change to a rule's match or to the rule list. Candidate order, strategy, affinity and fallback settings are preference-only. A model added to the catalog but referenced by no rule is preference-only. Any change the classifier does not recognize is widening.
8. **Import contract.** The contract that keeps the engine free of I/O is an AST check in `tests/test_import_contract.py` rather than the import-linter tool the framework named as an example. It needs no extra dependency, it also rejects clock and file calls, and a test proves it catches a planted violation.

## Alternatives considered

For item 6, adding an `E_LATENCY_CEILING` code now was rejected because its place in the filter order changes which code a model receives, and that deserves its own decision with fixtures. For item 3, refusing a request whose hint is outside the rule was rejected because hints are advisory and a refusal would break callers that send a default model name.

## Consequences

Gain: every edge the engine handles is written down, and each has a test that names it.

Cost: the latency ceiling a policy author might expect is unavailable until a later ADR, and lint says so explicitly.
