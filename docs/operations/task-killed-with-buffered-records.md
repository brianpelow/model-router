# Task killed with buffered records

## Signal

Alarms: evidence_buffer_depth on the orphaned buffer, chain_gap. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

A replacement task claims the orphaned buffer through a lease with a fencing token and flushes it under the original `writer_id` and `chain_epoch`, after the lease has expired by more than the maximum append time (5.4, 6.3). A writer that loses its lease stops appending.

## Triage

1. Find the orphaned buffer and confirm a claimant holds its lease.
2. If two writers appended under the same lease, the duplicate sequence number raises the chain-gap alarm. Go to the chain-gap runbook.

## Mitigate

- If no task claims the buffer, start one. The claim and the flush are automatic once a task holds the lease.

## Never

Never copy buffer files into the bucket by hand. The flusher writes once, keyed by first sequence, and a manual copy can break that.

## Recovered when

The orphaned buffer is flushed, its manifest is published, and `router verify` against the manifests reports no problem.
