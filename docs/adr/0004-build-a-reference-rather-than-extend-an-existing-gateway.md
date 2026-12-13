# ADR 0004: Build a reference rather than extend an existing gateway

- Status: Accepted
- Date: 2026-12-13
- Framework: v1.1

## Context

Open-source and managed AI gateways already proxy, route and meter.

## Decision

Build a reference implementation of the specification here, with an engine that can sit behind an existing gateway.

## Alternatives considered

Extending one existing gateway was rejected because it would tie the specification to that gateway's architecture and release cycle.

## Consequences

Gain: The specification is owned here, and the engine stays portable across gateways.

Cost: A new codebase to maintain, and features existing gateways already have are rebuilt.
