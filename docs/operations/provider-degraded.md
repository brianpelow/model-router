# One provider times out or throttles

## Signal

Alarms: fallback_rate, breaker_opens. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

Callers still get answers. The router moved their requests to the next eligible model in the ranked set, inside the request deadline and the tenant's retry budget (framework 6.3, 6.4). The breaker for the failing model opened on its error rate, so new decisions rank around it, and one probe at a time tests whether it has recovered.

## Triage

1. Find the model. `router records` on the evidence file, or the `model_router.outcome` attribute on attempt spans, shows which catalog id is failing and with which outcome (`timeout`, `throttled`, `server_error`).
2. Check whether one Region or one account quota is behind it. Throttling on a single provider usually means quota. Timeouts across providers usually mean the router's own network path.
3. Check the retry budget. If tenants are hitting it, `E_ALL_UNAVAILABLE` refusals rise even though other models are healthy.

## Mitigate

- Raise the provider quota, or wait out the provider's incident.
- If the model will be out for hours, block it with the kill switch so decisions stop ranking it at all, then make the block permanent or reverse it with a reviewed policy change (7.2).

## Never

Never add a model to a rule, lower a data class or relax a constraint to restore capacity. That is a widening change and goes through review with a simulate report (8.2).

## Recovered when

The breaker closes after a successful probe, fallback rate returns to its baseline, and attempt spans for the model show `ok` again.
