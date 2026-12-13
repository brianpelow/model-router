# Chain gap or duplicate sequence

## Signal

Alarms: chain_gap. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

Each record carries a writer id, an epoch, a sequence number and the previous record's hash. A missing number, a duplicate or a broken link shows here, and minute-level manifests in Object Lock anchor each head (3.4).

## Triage

1. Run `router verify` on the affected chain with its manifests. It names the sequence and the problem.
2. A duplicate under one epoch means two writers appended. Check lease history. A missing tail before a manifest suggests truncation.

## Mitigate

- Preserve everything. Copy the affected buffer and objects before any repair, and open a security incident if tampering is possible (Appendix D lists the residual window).

## Never

Never rewrite or renumber records to close a gap. The gap is the evidence.

## Recovered when

New records chain cleanly and the investigation of the gap is recorded.
