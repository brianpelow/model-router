# Roadmap

**Now (December 13, 2026): batches 2 and 3 are done, so the R1 library and CLI are built. R1 is released when outside practitioners pass the walkthrough gate. Batches 4 and 6 are done, so the R2 local gateway is built: it runs with Docker Compose, CI times a fresh clone to its first routed request, and it holds p99 router-added latency under 25 ms at 200 requests per second. R2 is released when its gate reads, and once it is decided whether the load gate uses bursty arrivals ([ADR 0020](docs/adr/0020-the-load-gate-under-sustained-traffic.md)). Batch 5 waits for the R1 gate. Nothing has been released.**

Releases are gated, not dated. Each gate is recorded here with the date it passed or failed. The working target is batches 1 to 4 and 6 within eight weeks of the framework's acceptance, by February 7, 2027. Batch 5 waits for the R1 gate.

The build follows the [framework](docs/framework.md), section 13. Each batch ends with CI green on main and its acceptance shown by command output, and each gets an independent review against the framework before merge. A box is ticked only when its acceptance criteria pass.

## Releases

| Release | Who it serves | Contents | Gate to proceed | Status |
|---|---|---|---|---|
| R1 | Policy authors and reviewers | Policy library and CLI: `lint`, `test`, `explain`, `replay`, `simulate` | At least two outside practitioners each author a policy over their own catalog from the docs alone and reach 0 lint errors within one working day, following [the walkthrough](docs/walkthrough.md) | Built, gate pending |
| R2 | Application engineers | Local gateway with Docker Compose, Chat Completions ingress, Bedrock and OpenAI-compatible adapters | First routed request within 15 minutes of cloning, and the supplied-versus-defaulted header rate read from observe-mode records | Built, gate pending |
| R3 | Platform teams | AWS reference deployment in Terraform | At least three issues or pull requests from people other than the maintainer within 90 days of R1 | Not started |

Developer experience is tracked by time to first routed request, refusals by reason code, and time from a refusal to a successful request (framework section 10.4).

## Batches

Numbered as in the framework. The local experience (batch 6) comes before AWS (batch 5) so engineers can try the router without an AWS account, and so the most expensive increment waits for evidence that people want it.

- [ ] **Batch 1. Scaffold and contracts.** JSON Schemas, illustrative examples, `AGENTS.md`, ADRs for each major decision, and golden decision fixtures written from the framework before any engine code. An outside-practitioner walkthrough of the schemas. *Built: schemas, examples, ADRs 0001 to 0010, 37 golden fixtures and a 122-entry requirements register, with writing the fixtures producing framework v1.1. The box stays open until the walkthrough is held.*
- [x] **Batch 2. The engine.** `decide()`, lint, lint diff, explain and test. Property tests prove that a preference never readmits an eliminated model, that fallback stays inside the eligible set and that callers can't widen their entitlements. An import contract proves the engine performs no I/O. *Done December 13, 2026: the engine reproduced all 37 golden fixtures, unedited, on its first run, so the central claim held. Built ahead of the batch 1 walkthrough at the maintainer's call; anything the walkthrough changes in the schema arrives through an ADR.*
- [x] **Batch 3. Evidence and cost.** Budget reservations, two-phase hash-chained records, replay, simulate and the FOCUS 1.5 cost export. Replay of 1,000 generated decisions must match exactly. *Done December 13, 2026: 1,000 generated decisions replay exactly, every tamper attack in the suite is detected, and concurrent requests cannot overspend a budget. Completes the R1 build; R1 ships when its gate passes.*
- [x] **Batch 4. Runtime.** Provider adapters, streaming, retries, breakers, session affinity and a fault-injection suite. *4a (adapters, Chat Completions ingress, retries, deadlines, breakers, retry budgets, rate limits, observe mode, streaming, configuration loading) is built. 4b (evidence buffer and flusher, lease takeover with fencing, control-plane cache limit) closed the batch on December 13, 2026: every fault in the section 13 list produces the expected codes and records.*
- [x] **Batch 6. Local experience.** Compose demo, docs, runbooks, migration guide and a load test. *Done December 13, 2026: the gateway runs from a fresh clone with two commands, CI times that run against the 15-minute target, a sample application migrates by configuration only, and the load test holds p99 router-added latency under 25 ms at 200 requests per second. Traces follow the OpenTelemetry GenAI conventions and pass an outside conformance check. Completes the R2 build. R2 ships when its gate reads.*
- [ ] **Batch 5. AWS reference.** Terraform modules, generated IAM, egress allowlist, reconciliation and a zone-loss experiment. Applied once to a sandbox account, measured, published with a dated cost and destroyed. *Ships R3.*

## Stop and pivot criteria

- If the walkthrough shows practitioners can't author a policy from the docs, R1 waits until the docs or the schema are revised, and the walkthrough runs again.
- If batch 2 can't produce an engine whose decisions replay exactly, the build stops for a redesign before any infrastructure is written. That is the framework's central claim, so it's tested first.
- If R1 draws no adoption signal within 90 days, scope holds at the library and the local gateway, and batch 5 isn't built.

## Not in framework v1.6

Semantic caching, PII redaction, learned routing as the decider, prompt rewriting, multi-Region active-active, the Responses API ingress, and agent identity or delegated authority. Each is a candidate for a later version, and none is promised.
