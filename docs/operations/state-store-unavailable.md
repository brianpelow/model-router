# State store unavailable

## Signal

Alarms: state_store_latency. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

Tenants that fail closed, the default, get 503 `E_STATE_UNAVAILABLE` before any decision is recorded (6.3, D8). Tenants that declared fail-open run against a local per-task cap and appear in the daily exceptions report.

## Triage

1. Confirm whether reads, conditional writes or both are failing.
2. List tenants with `fail_mode: open` in the policy. Their spend during the outage is bounded by the local cap only.
3. In the local gateway the state store is in memory, so this failure means the process itself is unhealthy.

## Mitigate

- Restore the store. In the AWS reference it is DynamoDB, so this is a regional dependency (6.3).
- After recovery, reconcile fail-open spend against the daily cost export.

## Never

Never switch a tenant to fail-open during an incident. Fail-open is a declared relaxation and a widening change (3.2, 8.2).

## Recovered when

`E_STATE_UNAVAILABLE` stops and state-store latency returns to its baseline.
