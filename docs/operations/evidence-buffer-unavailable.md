# EFS unavailable

## Signal

Alarms: evidence_buffer_depth (stops reporting), evidence_tail_repaired, 503 E_EVIDENCE_UNAVAILABLE. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

Every request is refused with 503 `E_EVIDENCE_UNAVAILABLE`, because no decision record can be made durable before dispatch (6.3, P5). The reservation for each refused request is released.

## Triage

1. Confirm the mount and the access point from a task.
2. Check whether the sink was poisoned by a failed rollback. A poisoned buffer refuses every later append until its writer rolls to a new epoch (ADR 0013, ADR 0017).
3. In the local gateway the buffer is the evidence file, so check disk space and permissions on `MR_EVIDENCE`. If `evidence_tail_repaired` fired at start, the previous process died during an append. Its detail says whether the last record only lacked its newline, which was restored, or whether torn bytes were moved to a `.torn-<offset>` file beside the evidence file. Torn bytes were never committed, so no request was dispatched on them. Keep the file for the investigation.

## Mitigate

- Restore the file system. Replace tasks whose buffer was poisoned. The replacement claims the buffer by lease and continues the chain (6.3).

## Never

Never point the router at a temporary local disk to keep serving. A record that does not survive task replacement is not durable.

## Recovered when

Appends succeed, refusals stop, and `router verify` reports no gap across the outage.
