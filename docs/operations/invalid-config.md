# Invalid config pushed

## Signal

Alarms: config_rejected, config_hash_change_outside_deploy. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

A configuration that fails schema validation, lint errors or loading is rejected, the last known good stays active, and `config_rejected` fires with the first findings (6.3). Findings that only say time has passed (stale prices, an observe-mode review date) do not block a load (ADR 0014). The local gateway loads its configuration once at start, so there it has no last known good: it raises the alarm and does not start.

## Triage

1. Read the alarm detail, then run `router lint` on the same files to see every finding.
2. For `config_hash_change_outside_deploy`, compare the hash in recent decision records with the deployed commit. A hash nobody deployed is a security event. Go to the security detections runbook.

## Mitigate

- Fix the configuration in a pull request. CI runs lint, the expectation tests and simulate before it can merge (4.5).

## Never

Never write config to the bucket or task directly. Only the deploy pipeline sets the pinned hash (7.1).

## Recovered when

The next decision records carry the new `policy_sha256` and `catalog_sha256`, and their `config_provenance` names the pull request.
