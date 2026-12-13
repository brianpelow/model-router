# ADR 0013: Decisions from the independent review of batch 3

- Status: Accepted with framework v1.3
- Date: 2026-12-13
- Framework: v1.3

## Context

A reviewer who did not build batch 3 reproduced one critical and nine major findings, plus four minor ones. Each finding was reproduced with a script before it was reported. Fixing them settled fourteen points the framework and ADR 0012 left open. The item numbers below are the ones cited in code comments.

## Decision

1. **Overage is capped by every other budget.** A hold against a downgrade budget's overage is charged to that overage and also to every other budget the tenant has. The overage available is the smaller of the overage left and what each other budget has left. Before this, a tenant whose daily budget downgraded could keep spending past a monthly budget set to reject. Budgets are keyed by their position in the tenant's list, so two budgets with the same period never share a ledger.
2. **Settlement is idempotent, and a late outcome is the true-up.** If the expired-hold reconciler settles a hold while the call is still running, the call's own settlement charges only the difference and its outcome record supersedes the synthesized one. Simulation and the cost export use the outcome that stands for each decision, so nothing is counted twice. Enforcing the request deadline in dispatch arrives with the adapters in batch 4.
3. **A failed append is rolled back.** The file sink truncates to its previous length when a write or fsync fails, so a record that was never committed cannot stay in the file. If the rollback fails too, the sink refuses every later write, and the writer must start a new epoch. This fails closed.
4. **A reservation lost to a race is recorded as one.** When a concurrent request takes the budget between snapshot and reservation, the decision record carries `reservation_conflict: true`, the engine's ranking and a 402 refusal. Replay checks that the engine would have dispatched and that the recorded refusal is the 402.
5. **A routing header given twice is refused.** Header names are case-insensitive, so `x-route-task` and `X-Route-Task` in one request are the same header with two values. The request is refused with 400 `E_BAD_HEADER`, because no single value can be trusted and the record could not show which one was routed.
6. **Built-in attribute names are reserved.** A policy may not declare a custom attribute named `task_type`, `data_class` or `max_tokens`. Such a policy does not load.
7. **Simulation re-prices the attempt that served.** Failed attempts were made under the old ranking and say nothing about the new one. Requests that were billed but never served keep their cost unless the new configuration would refuse them before dispatch.
8. **Epochs are linked.** A new epoch's first record links to the previous epoch's head. `router verify` reports a missing epoch, and, when manifests are supplied, every epoch except the newest without a manifest.
9. **Custom attributes are recorded.** Every declared attribute a caller sends appears in the record's `attributes` with provenance `supplied` or `attested`, and an attested value carries its attester, as section 3.4 requires.
10. **A downgrade keeps the matched rule's requirements.** The downgrade rule supplies the candidates and the cost ceiling. The matched rule's required capabilities still apply, and the higher of the two quality floors applies. If the downgrade cannot serve the request, the original 402 `E_BUDGET` and its eliminations are returned and the record is not marked downgraded. This amends item 4 of ADR 0012.
11. **Cost is never dropped from the export.** An outcome whose decision is outside the export window, such as a request decided before midnight and settled after, is reported under the tenant `unattributed`.
12. **One currency per catalog.** Section 3.1 requires one currency per deployment. A catalog with prices in two currencies no longer loads, because costs are summed across models.
13. **Unlimited budget is recorded as null.** JSON has no infinity. A tenant with no budget records `budget_remaining: null`, and replay reads null as unlimited.
14. **Malformed records are reported, not fatal.** `router verify` reports a record missing its chain fields as a problem instead of failing with a traceback.

## Review

The reviewer confirmed that, within one epoch, the hash, link, gap and duplicate checks held. It also confirmed that manifests detect truncation, that downgrade does not loop, that P5 blocked dispatch when the decision record could not be written, and that synthesized outcomes pass their schema. The concurrency test passed for the wrong reason: every refusal came from the snapshot, so the reservation check was never exercised. It now holds every request at a barrier after its snapshot, so the reservation is the only guard. Its control store places real holds and skips only the check. `tests/test_review3_regressions.py` reproduces each finding with the reviewer's input.
