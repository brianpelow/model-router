# ADR 0009: Commit evidence to EFS and anchor it in S3 Object Lock

- Status: Accepted
- Date: 2026-12-13
- Framework: v1.1

## Context

P5 requires a durable record before any request leaves for a model, and evidence must be immutable for its retention period.

## Decision

The durable commit point is a synced append to a buffer on EFS. A flusher copies records in batches to S3 with Object Lock in compliance mode, and chain-head manifests anchor the chain every minute.

## Alternatives considered

DynamoDB Streams and a managed ledger database were rejected on cost and on retention control.

## Consequences

Gain: Immutable retention at low cost, with a durable commit before dispatch.

Cost: EFS latency counts inside the 25 ms budget, and compliance-mode locks prevent early deletion.
