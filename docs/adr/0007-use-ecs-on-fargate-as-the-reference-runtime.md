# ADR 0007: Use ECS on Fargate as the reference runtime

- Status: Accepted
- Date: 2026-12-13
- Framework: v1.1

## Context

The router must stream responses and serve long generations.

## Decision

The AWS reference deployment runs on ECS Fargate behind an internal load balancer, statically stable across two Availability Zones. A Lambda variant is deferred.

## Alternatives considered

Lambda was deferred because request-time limits suit streaming and long generations poorly. EKS was rejected because cluster operations are out of proportion for one service.

## Consequences

Gain: Streaming and long requests without cluster operations.

Cost: An always-on fixed cost at low volume.
