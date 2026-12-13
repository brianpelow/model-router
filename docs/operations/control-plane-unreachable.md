# Control-plane table unreachable

## Signal

Alarms: control_plane_refresh_failed, control_plane_refresh_age. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

Tasks keep the last kill-switch entries and revocations they read for at most 60 seconds, then refuse every request with 503 `E_CONTROL_PLANE_UNAVAILABLE` (6.3). An alarm fires on the first failed refresh. Credentials, revocations and kill-switch entries never fail open.

## Triage

1. Check the refresh age on each task and how far it is from the cache limit.
2. Check the task role's read permission on the table and the endpoint path to it.

## Mitigate

- Restore read access. Refusals stop on the next successful refresh, which runs every 10 seconds (7.2).

## Never

Never raise the cache limit during an incident. A longer limit means a revoked key or a blocked model stays usable for longer.

## Recovered when

Refresh age returns to under 10 seconds and `E_CONTROL_PLANE_UNAVAILABLE` stops.
