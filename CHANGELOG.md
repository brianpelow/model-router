# Changelog

All notable changes to this project are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and releases will follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Batch 4b, the durability path: a synced evidence buffer that refuses when full or unreachable, a write-once flusher with chain-head manifests, leases with fencing tokens so a replacement task flushes a killed task's records under the original chain, and a control-plane cache that refuses every request once its entries pass the age limit. The section 13 fault-injection suite passes, and every requirement through batch 4 has a test. An independent review found two critical issues (a duplicated chain after a flusher crash, and a chain fork by a writer that had lost its lease) and five major ones, all fixed by moving the fence into the storage and making the mark compare-and-set. Framework v1.5 folds in ADRs 0016 and 0017. 615 tests.
- Batch 4a, the runtime: Bedrock Converse, OpenAI-compatible and scripted provider adapters with contract tests; a FastAPI Chat Completions ingress with tenant and attester keys, the Appendix B error envelope, dry-run and server-sent-event streaming; retries with backoff, `Retry-After` and deadlines; per-model breakers, retry budgets and rate limits; observe mode; fail-closed state with declared fail-open; provider-reported model checks; stale price flags; and a configuration loader that keeps the last known good. FastAPI, httpx and boto3 are optional extras. An independent review found one critical issue (adapters sent the caller's uncapped `max_tokens`, so spend could pass the hold) and ten major ones, all fixed with regression tests. Framework v1.4 folds in ADRs 0014 and 0015. 568 tests.
- Batch 3, evidence and cost: budget reservations with downgrade and overage, two-phase hash-chained decision and outcome records, chain-head manifests, and the `verify`, `replay`, `simulate` (with `--block-provider`) and `export-cost` commands. A reference pipeline shows the commit point: no request is dispatched without a durable decision record. 1,000 generated decisions replay exactly. An independent review found one critical and nine major issues, including overage spend that got around a second budget and replay that passed edited records; all are fixed with regression tests. Framework v1.3 folds in ADRs 0012 and 0013. 468 tests.
- Batch 2, the engine: `decide()`, a pure function that reproduces all 37 golden fixtures unedited; lint for every rule in framework section 4.5; `lint --diff` change classification for review tiers; `explain`; and `test` for expectation fixtures, all behind a `router` command. Property tests for P1, P2, P3 and P8, an import contract that keeps the engine free of I/O, and a gate that fails CI if a shipped requirement has no test. An independent review found two critical and eight major issues, all fixed with regression tests. 405 tests.
- Batch 1 contracts: JSON Schemas for the catalog, policy, request headers, decision and outcome records and cost export, generated from `schema/_build.py`; illustrative examples; 37 golden decision fixtures written before any engine code; a requirements register of 122 IDs; `AGENTS.md`; ADRs 0001 to 0010; the FOCUS 1.5 mapping; a lint and test job in CI.
- Framework v1.0, the accepted requirements baseline, tagged `framework-v1.0`, and its review history.
- README and ROADMAP.
- Security policy, contributing guide, code of conduct, support guide and citation file.
- Issue forms, pull request template, code owners, Dependabot, and CI and security workflows with actions pinned to commit SHAs.

### Changed

- Framework v1.2 folds in ADR 0011, fourteen decisions made while building and reviewing the engine. `max_latency_tier` is reserved until an ADR assigns it a reason code.
- Framework v1.1 folds in ADR 0010: fifteen clarifications found while writing the golden fixtures, including two new refusal codes (`E_ENTITLEMENT`, `E_UNDECLARED_ATTRIBUTE`). v1.0 is kept in `docs/framework/versions/`.
