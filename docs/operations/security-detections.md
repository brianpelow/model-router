# Security and spend detections

## Signal

Alarms: auth_failure_spike, unexplained_control_plane_write, data_class_or_residency_spike, observe_would_refuse, budget_burn_anomaly. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

These detections come from records and audit logs, not from a failing component (7.2). The router has already refused what it should refuse. The detection says someone is trying something or a tenant's behavior changed.

## Triage

1. `auth_failure_spike`: find the source and the key prefix. Revoke a leaked key through the control plane.
2. `unexplained_control_plane_write`: a write with no recorded activation. Treat as a credential compromise of the operator role.
3. `data_class_or_residency_spike`: a tenant sending data its models cannot take. Talk to the tenant. It is often a mislabeled header, sometimes probing.
4. `observe_would_refuse`: an observe-mode tenant sent requests the filters would have refused for data class or residency. Each one is a real exposure while observe mode lasts (8.3).
5. `budget_burn_anomaly`: spend rising faster than the tenant's history. Check for a runaway agent loop (ASI10 is recorded, not controlled).

## Mitigate

- Use the kill switch to disable a tenant or revoke a credential within 10 seconds, then make it permanent or reverse it with a policy change (7.2).

## Never

Never widen an entitlement to make a detection stop.

## Recovered when

The detection clears and the follow-up policy change, if any, is merged.
