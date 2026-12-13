# Every eligible model unavailable

## Signal

Alarms: burn_rate (through router availability), fallback_rate. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

Requests whose eligible models all failed get 503 `E_ALL_UNAVAILABLE` with `Retry-After`. No constraint was relaxed to find another model (6.3). Each refusal has a decision record and an outcome record listing every attempt.

## Triage

1. Read one refusal's outcome record: the attempts show whether every model failed the same way.
2. Check whether the eligible set was small to begin with. `router lint` warns when a rule's eligible set for a data class depends on one provider. `router simulate --block-provider` shows which requests that provider alone serves.
3. Check breaker state across tasks. Breakers are local to each task, so one task can refuse while another serves.

## Mitigate

- Restore the provider, or wait for its incident to clear.
- If a rule depends on one provider, add an approved model from another provider through a reviewed policy change. Do it after the incident, with a simulate report, not during it.

## Never

Never route restricted data to a model that was not approved for it to stay up. The router is built to refuse instead, and the refusal is the correct outcome.

## Recovered when

503 `E_ALL_UNAVAILABLE` returns to baseline and routed success per tenant recovers.
