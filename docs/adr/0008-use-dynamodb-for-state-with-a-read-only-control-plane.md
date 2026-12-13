# ADR 0008: Use DynamoDB for state with a read-only control plane

- Status: Accepted
- Date: 2026-12-13
- Framework: v1.1

## Context

Budgets need atomic reservations, sessions need pins, and the kill switch needs a store the router cannot modify.

## Decision

Request state lives in one DynamoDB table on demand. Control-plane entries live in a separate table the task role can read and cannot write.

## Alternatives considered

ElastiCache was rejected because it adds servers to run and weaker durability for reservations. RDS was rejected for the same operational weight.

## Consequences

Gain: Conditional writes for reservations, and a kill switch a compromised task cannot undo.

Cost: A hard regional dependency, and the router fails closed when it is lost.
