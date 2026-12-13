# ADR 0011: Decisions made while building the engine

- Status: Accepted with framework v1.2
- Date: 2026-12-13
- Framework: v1.2

## Context

Batch 2 built `decide()`, lint, lint diff, `explain` and `test` against framework v1.1 and ADR 0010. The engine reproduced all 37 golden fixtures, unedited, on its first run. Building it, and an independent review of what was built, met fourteen points the framework did not settle, mostly at the edges of request validation and change classification. AGENTS.md requires each one to be recorded rather than resolved silently in code.

## Decision

1. **Unknown tenant.** A request for a tenant the policy does not define is refused with 400 `E_ENTITLEMENT`.
2. **Header validation.** An `X-Route-*` header the contract does not define, a data class not in `defaults.data_classes`, or a custom attribute value outside its declared values is refused with 400 `E_BAD_HEADER`. An undeclared custom attribute stays `E_UNDECLARED_ATTRIBUTE`. Checks run in this order: header names and values, undeclared attributes, task entitlement, data class entitlement, attester credentials.
3. **Hints outside the rule.** A hint naming a model the matched rule does not list is ignored and reported as `ignored_unknown`, the same as a name the catalog does not know. The router never routes outside the matched rule. A hint equal to an honored pin is `applied`.
4. **Delegated selection.** The decision record marks `delegated_selection` when the first-ranked target is a prompt router. The outcome record marks it for the target that actually served.
5. **No matching rule.** If no rule matches, which lint prevents by requiring a catch-all, the request is refused with 422 `E_NO_ELIGIBLE` and no rule.
6. **Latency ceiling reserved.** Section 3.2 listed a latency ceiling among a rule's constraints, but Appendix B has no reason code for it. `max_latency_tier` is reserved: lint rejects it and the engine refuses to load a policy that uses it, until an ADR assigns a reason code and its place in the filter order.
7. **Change classification.** `router lint --diff` classifies by effect on eligibility. Anything that can admit a model to more requests is widening. That includes a lower price, a higher quality tier, a lower output limit (all three can pass cost or quality limits), a larger context window, an added candidate, and any change to a rule's match or to the rule list. Candidate order, strategy, affinity and fallback settings are preference-only. A model added to the catalog but referenced by no rule is preference-only. Any change the classifier does not recognize is widening.
8. **Import contract.** The contract that keeps the engine free of I/O is an AST check in `tests/test_import_contract.py` rather than the import-linter tool the framework named as an example. It needs no extra dependency, it also rejects clock, file and dynamic-import calls, and a test proves it catches ten planted violations.
9. **Header names are case-insensitive.** HTTP/2 lowercases every header name, so `x-route-task` and `X-Route-Task` are the same header. Attribute names after the prefix are lowercase, as declared.
10. **Long-context prices.** When the input exceeds a band's `above_input_tokens`, that band's rates apply to the whole request, and the highest threshold exceeded wins. Worst-case cost, and therefore `E_COST_CEILING`, `E_BUDGET` and the hold, use those rates.
11. **Dates are UTC.** `retire_after` is compared with the snapshot clock's UTC date, so one instant gives one answer whatever offset it is written with.
12. **Kill switch in the snapshot.** The snapshot carries the control-plane entries in force: a blocked model is removed with `E_STATUS`, and a disabled tenant is refused with 400 `E_ENTITLEMENT`.
13. **Hint equal to an honored pin** is `applied` under every strategy. This settles the conflict between item 3 here and item 9 of ADR 0010.
14. **Deferred to the batches that build them.** Budget downgrade (`on_exhaust: downgrade` with `overage_limit`) needs reservation and overage state, so it arrives with reservations in batch 3. Observe mode (P9) needs dispatch, so it arrives with the runtime in batch 4. The decision already records the tenant's mode. Until then a downgrade budget behaves as `reject`, which errs toward refusal.

## Review

A reviewer who did not build the engine checked it against the framework and reproduced every finding with concrete inputs. The two critical findings were in change classification. Removing a quality floor was classified as narrowing. Setting a tenant's class ceiling where none had been set ignored the policy default and was also classified as narrowing. Either one would have let a change that needs two approvers through with one. Both are fixed and covered by tests, along with eight major and three minor findings, and five tests that passed for the wrong reason now assert what they claim. `tests/test_review_regressions.py` reproduces each finding with the reviewer's own input.

## Alternatives considered

For item 6, adding an `E_LATENCY_CEILING` code now was rejected because its place in the filter order changes which code a model receives, and that deserves its own decision with fixtures. For item 3, refusing a request whose hint is outside the rule was rejected because hints are advisory and a refusal would break callers that send a default model name.

## Consequences

Gain: every edge the engine handles is written down, and each has a test that names it.

Cost: the latency ceiling a policy author might expect is unavailable until a later ADR, and lint says so explicitly.
