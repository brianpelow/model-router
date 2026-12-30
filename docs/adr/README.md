# Architecture decision records

Each ADR records one decision: its context, what was chosen, the alternatives and what the choice costs. A change to a requirement in the [framework](../framework.md) needs an ADR and a framework version bump.

| ADR | Decision | Status |
|---|---|---|
| [0001](0001-record-the-framework-as-the-requirements-baseline.md) | Record framework v1.0 as the requirements baseline | Accepted |
| [0002](0002-decide-routes-with-a-deterministic-policy.md) | Decide routes with a deterministic policy | Accepted |
| [0003](0003-run-as-a-central-service-with-an-embeddable-library.md) | Run as a central service with an embeddable library | Accepted |
| [0004](0004-build-a-reference-rather-than-extend-an-existing-gateway.md) | Build a reference rather than extend an existing gateway | Accepted |
| [0005](0005-carry-routing-attributes-in-headers.md) | Carry routing attributes in headers | Accepted |
| [0006](0006-put-ingress-protocols-behind-adapters.md) | Put ingress protocols behind adapters | Accepted |
| [0007](0007-use-ecs-on-fargate-as-the-reference-runtime.md) | Use ECS on Fargate as the reference runtime | Accepted |
| [0008](0008-use-dynamodb-for-state-with-a-read-only-control-plane.md) | Use DynamoDB for state with a read-only control plane | Accepted |
| [0009](0009-commit-evidence-to-efs-and-anchor-it-in-s3-object-lock.md) | Commit evidence to EFS and anchor it in S3 Object Lock | Accepted |
| [0010](0010-clarifications-found-while-writing-the-golden-fixtures.md) | Clarifications found while writing the golden fixtures | Accepted with framework v1.1 |
| [0011](0011-decisions-made-while-building-the-engine.md) | Decisions made while building the engine | Accepted with framework v1.2 |
| [0012](0012-decisions-made-while-building-evidence-and-budgets.md) | Decisions made while building evidence, replay and budgets | Accepted with framework v1.3 |
| [0013](0013-decisions-from-the-batch-3-review.md) | Decisions from the independent review of batch 3 | Accepted with framework v1.3 |
| [0014](0014-decisions-made-while-building-the-runtime.md) | Decisions made while building the runtime | Accepted with framework v1.4 |
| [0015](0015-decisions-from-the-batch-4a-review.md) | Decisions from the independent review of batch 4a | Accepted with framework v1.4 |
| [0016](0016-decisions-made-while-building-the-durability-path.md) | Decisions made while building the durability path | Accepted with framework v1.5 |
| [0017](0017-decisions-from-the-batch-4b-review.md) | Decisions from the independent review of batch 4b | Accepted with framework v1.5 |
| [0018](0018-decisions-made-while-building-the-local-experience.md) | Decisions made while building the local experience | Accepted with framework v1.6 |
| [0019](0019-decisions-from-the-batch-6-review.md) | Decisions from the independent review of batch 6 | Accepted with framework v1.6 |
| [0020](0020-the-load-gate-under-sustained-traffic.md) | Holding the load gate under sustained traffic | Accepted, no framework change |
