# ADR 0002: Decide routes with a deterministic policy

- Status: Accepted
- Date: 2026-12-13
- Framework: v1.1

## Context

Routing could be decided by a declared policy, by a learned router that predicts quality for the price, or by a cascade that escalates on a quality check. Regulated adopters must show that restricted data reached only approved models and spend stayed within limits.

## Decision

The routing decision is a pure function of declared attributes, a reviewed policy, a model catalog and a runtime snapshot (P1). Learned routers are allowed as targets the policy may send to, or as recorded input signals, never as the decider (section 4.6).

## Alternatives considered

A learned router as the decider was rejected because a prediction cannot be replayed or traced to an approved rule. A cascade was rejected because escalation on a quality check makes the path depend on model output.

## Consequences

Gain: Replayable proof of every decision.

Cost: Policies must be written and maintained by people, and there is no automatic quality optimization.
