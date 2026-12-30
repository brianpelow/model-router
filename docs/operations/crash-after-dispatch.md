# Task crashes after dispatch

## Signal

Alarms: reconciler_failed, late_settle_unmatched. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

The request's hold expires after its total deadline plus a margin. The reconciler settles it at the full hold and writes a synthesized outcome record with `outcome: unknown`, so a call that may have billed is never left uncharged (4.2). Daily provider reconciliation trues the charge up.

## Triage

1. `router verify` lists decisions without an outcome. After the hold expires each should gain a synthesized one.
2. If `reconciler_failed` fired, read its detail. The reconciler runs on a timer in every task. A persistent failure leaves holds unsettled and budgets overstated.
3. If `late_settle_unmatched` fired, a request reported back more than 15 minutes after its hold expired, long past its deadline, and the router had already forgotten the settled hold. Its outcome is recorded, but the reconciler's full-hold charge stands. The detail is the reservation id; correct the charge in the daily reconciliation, and look for the adapter or provider call that overran its timeout.

## Mitigate

- Fix what stops the reconciler (usually the evidence sink or the state store) and let it run.
- Match synthesized outcomes against provider usage in the daily reconciliation.

## Never

Never delete an unsettled hold by hand. Settling at the full hold is the conservative charge, and reconciliation corrects it with evidence.

## Recovered when

`router verify` shows no decision without an outcome older than the hold window.
