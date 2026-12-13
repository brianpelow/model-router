# ADR 0012: Decisions made while building evidence, replay and budgets

- Status: Accepted with framework v1.3
- Date: 2026-12-13
- Framework: v1.3

## Context

Batch 3 built the two-phase evidence chain, `router verify`, `router replay`, budget reservation, budget downgrade, `router simulate` with `--block-provider`, and the FOCUS-aligned cost export. A thousand generated decisions replay exactly, and every tamper attack in the test suite is detected. Building it met eight points the framework did not settle. AGENTS.md requires each to be recorded rather than resolved silently in code.

## Decision

1. **The decision record carries the request.** Replay has to rebuild the engine's inputs from the record alone. The record therefore holds a `request` block: the `X-Route-*` headers exactly as received, the estimated input tokens, `max_tokens`, the model hint and the attester. Only routing headers are kept. Prompt and completion text stay excluded, as [D9] requires.
2. **The snapshot block is complete.** The record's `state_snapshot` holds everything `decide()` read from shared state: open circuits, remaining budget, the session pin, blocked models, disabled tenants and the downgrade in force. Anything the engine reads is recorded, so replay never depends on state that has since changed.
3. **Which budget binds.** A tenant may have several budgets. The binding budget is the one with the least remaining. Its `on_exhaust` decides what happens when it is exhausted.
4. **Downgrade semantics.** When the binding budget is a downgrade budget, the state store puts `{rule_id, overage_remaining}` in the snapshot. If the first decision is refused with 402 `E_BUDGET`, the engine decides again under the downgrade rule, forced without matching, and the overage allowance stands in for the budget. The record marks `downgraded: true`. A reservation against overage draws down the overage, and when the overage is spent the tenant is refused with 402. Every other refusal is returned as it was, because a downgrade never relaxes a policy constraint. This replaces item 14 of ADR 0011, under which a downgrade budget behaved as `reject`.
5. **Model families and conversion factors.** The catalog gains an optional `family` field. `router simulate` keeps the recorded cost for any request whose decision does not change. When the new first choice is in the same family as the model that served, it reuses the recorded token counts. Across families it applies a declared low and high factor, 0.8 and 1.25 by default and set with `--token-factor`, and reports the range. A model with no family is treated as its own family.
6. **Lost outcome records.** If the decision record is durable but the outcome write fails, the response is still returned, because the call has already been made and billed. The hold is settled from reported usage. `router verify` lists every decision that reserved budget and has no outcome, which is the completeness check section 8.4 relies on.
7. **Chain verification.** `router verify` checks sequence gaps and duplicates, each record's hash, each record's link to the one before it, and, given chain-head manifests, that every anchored head exists unchanged. A record can only be edited undetected by rewriting every later record and every anchored manifest.
8. **Reference state and sinks.** The in-memory state store, with reservations taken under a lock, and the fsynced file sink are references for the contract that DynamoDB conditional writes and the EFS buffer meet in batch 5. They are not production components, and nothing in the engine depends on them.

## Consequences

Records are larger by the request block, roughly a few hundred bytes. Replay needs only the record and the two configuration files named by hash. Simulation results stay a range, never a point estimate, and the quality caveat is printed on every run.
