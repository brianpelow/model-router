# Router availability error budget burning

## Signal

Alarms: burn_rate. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

Burn-rate alerts use a fast pair (1 hour and 5 minutes) and a slow pair (6 hours and 30 minutes) against the 99.9 percent router availability objective over 28 days (6.1, 6.2). Router availability counts requests failed by the router itself, not refusals the policy intended.

## Triage

1. Break failures down by reason code. `E_STATE_UNAVAILABLE`, `E_EVIDENCE_UNAVAILABLE` and `E_CONTROL_PLANE_UNAVAILABLE` are the router's own. `E_ALL_UNAVAILABLE` is the providers'.
2. Open the runbook for the code that dominates.

## Mitigate

- At 50 percent of the budget consumed, pause non-urgent policy changes. At 100 percent, freeze router and policy deployments except fixes for the cause (6.2).

## Never

Never meet the objective by relaxing a fail-closed default.

## Recovered when

The burn rate falls below both alert thresholds.
