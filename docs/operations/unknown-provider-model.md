# Provider reports a model outside the catalog

## Signal

Alarms: unknown_provider_model. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

The request fails with 502 `E_MODEL_MISMATCH`, the attempt is recorded as `model_mismatch`, and the alarm fires (4.6, 6.3). For a prompt-router target, a reported model outside its declared members is the same failure.

## Triage

1. Read the alarm detail: it names the catalog id and the model the provider reported.
2. Decide whether the provider renamed a model, a prompt router gained a member, or something is routing traffic where it should not.

## Mitigate

- If the reported model is legitimate, add it to the catalog entry (or the prompt router's members) through a reviewed catalog change with its approval reference.
- Until then, block the catalog entry with the kill switch if mismatches continue.

## Never

Never loosen the reported-model check. It is how the router proves which model actually saw the data.

## Recovered when

The alarm stops and attempts for the entry are `ok`.
