# ADR 0003: Run as a central service with an embeddable library

- Status: Accepted
- Date: 2026-12-13
- Framework: v1.1

## Context

The engine could run as a central service, a sidecar beside each application, or only as a library.

## Decision

Ship a central service as the reference deployment, and ship the engine and meter as a library with no network dependency, so an adopter can embed them behind an existing gateway.

## Alternatives considered

A sidecar per application was rejected because it multiplies evidence chains and enforcement points. A library alone was rejected because it leaves enforcement to each application.

## Consequences

Gain: One enforcement point and one evidence chain, with an embedding path for adopters who keep their gateway.

Cost: The service sits in the critical path of every model call and needs an on-call rotation.
