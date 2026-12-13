# ADR 0006: Put ingress protocols behind adapters

- Status: Accepted
- Date: 2026-12-13
- Framework: v1.1

## Context

Clients speak different protocols, and the recommended protocol for new projects can change.

## Decision

Ingress protocols sit behind adapters that translate into one canonical internal request. Version 1 ships the OpenAI-compatible Chat Completions adapter.

## Alternatives considered

Hard-wiring one protocol was rejected because a protocol change would then reach the engine.

## Consequences

Gain: New protocols, such as the Responses API, add without touching the engine.

Cost: Translation gaps between protocols must be documented and tested.
