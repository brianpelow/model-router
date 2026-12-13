# Model Router: Framework and Requirements

**Learned routers can advise. Policy decides, and every decision carries its proof.**

Status: Accepted. Version 1.6, December 13, 2026. Version 1.1 folded in the fifteen clarifications in ADR 0010, found while writing the golden decision fixtures. Version 1.2 folded in ADR 0011, fourteen decisions made while building and reviewing the engine. Version 1.3 folded in ADR 0012, eight decisions made while building evidence, replay and budgets, and ADR 0013, fourteen decisions from their independent review. Version 1.4 folded in ADR 0014, fifteen decisions made while building the runtime, including six response codes and the documented runtime defaults, and ADR 0015, thirteen decisions from its independent review. Version 1.5 folded in ADR 0016, seven decisions made while building the durability path (the buffer, flusher, lease with fencing, manifests and control-plane cache), and ADR 0017, nine decisions from its independent review. Version 1.6 folds in ADR 0018, thirteen decisions made while building the local experience (the gateway, trace context, telemetry, the latency measurement, the load test and the timed quickstart), and ADR 0019, twelve decisions from its independent review, including the worker pool, collector and encoding changes that hold router-added latency with a realistic number of requests in flight. Regulatory and standards references are current as of that date. Changes to this document require an ADR and a version bump. Earlier versions are in `docs/framework/versions/`.

## Summary

This document sets the requirements for `model-router`. Sections 2 through 13 are binding, and section 14 records the decisions and defaults they rest on. Teams that call more than one model today choose models inside application code, so nobody can show which model saw which data or what it cost. Without a shared control point, every team rebuilds eligibility, metering and evidence on its own, and none of them can hand an examiner the result.

A model router is the control point between applications and the models they call. For each request it decides which model serves it, under which constraints and at what cost, and it records why. This repository specifies that control point as a deterministic policy engine and ships a reference implementation that runs locally and deploys to AWS with Terraform.

The test a regulated adopter has to pass is simple to state. It must show that restricted data never reached an unapproved model and that spend stayed inside an approved limit. A learned prediction cannot carry that proof. A rule, a hash of the reviewed policy that contained it and a replayable decision record can. Learned routers, including Amazon Bedrock Intelligent Prompt Routing, plug in as targets or as recorded input signals, and never replace the policy.

The framework names its own falsification test. If batch 2 cannot produce a pure engine whose decisions replay exactly, the build stops for a redesign before any infrastructure is written.

### At a glance

| | |
|---|---|
| Outcome | Any model call made through the router can be traced, in one command and under one minute, to the reviewed rule that allowed it, the models it excluded and what it cost |
| Who it serves | Application engineers calling models, policy authors on a platform team, risk and audit reviewers (section 1.3) |
| Releases | R1 policy library and CLI after batch 3. R2 local gateway after batches 4 and 6. R3 AWS reference after batch 5, which starts only once the R1 adoption gate reads (section 13) |
| Target window | Batches 1 to 4 and 6 within eight weeks of approval. Batch 5 follows the R1 adoption gate [D13] |
| Run cost | About $200 to $240 a month fixed for a Bedrock-only deployment. About $780 to $820 with third-party providers, because the egress firewall in two zones is then required, and its pricing covers the NAT gateway. Plus about $2.50 to $3.50 per million requests, about $0.65 more per million for firewall processing of third-party traffic plus internet data transfer, and the adopter's own on-call and review time. All estimated [D11] (section 9) |
| Owner | The repository maintainer owns the code, the schemas and ADR approval. Adopters own their own deployments (section 8.1) |
| Top risks | Fail-closed design stops AI features when the router is down, mitigated by multi-AZ static stability, the error budget policy in section 6 and time-boxed observe mode (section 5.7) for adopters who cannot yet accept fail-closed. Teams bypass the router by calling providers directly, mitigated by the deny policy and reconciliation in section 8.4. Adopters lack evaluation evidence to populate quality tiers, mitigated by an explicit `unevaluated` tier (section 3.1) |

## 1. Every team calling more than one model needs one control point, and it should decide by policy

### 1.1 What a router does

Every request to a model carries the same questions: which models may see this data, which of those can do the task, and which of those should do it given cost, latency and current health. Without a router, each application answers them in its own code and nothing records the answer. A router answers them once, from configuration, behind an API applications already know how to call. It owns four jobs.

1. Eligibility. Remove every model the request may not reach, for reasons of data classification, residency, capability, context size or status.
2. Selection. Rank the remaining models by a declared strategy and pick one.
3. Resilience. When the chosen model fails in a retryable way, move to the next eligible model without breaking a constraint.
4. Metering and evidence. Count tokens, price the call, charge it to a budget and write a record a third party can audit.

### 1.2 The approaches, and why this one

Public research and products take three broad approaches to selection. Rule or policy routing decides from declared attributes. Learned routing predicts which model will answer best for the price. RouteLLM, from LMSYS and the Berkeley Sky Computing group, trained routers on preference data. Amazon Bedrock Intelligent Prompt Routing predicts response quality per request and routes within one model family. Cascades try a cheaper model first and escalate on a quality check. Benchmarks such as RouterBench (2024) and LLMRouterBench (2026) exist because learned approaches are hard to compare and reproduce.

Policy routing is the spine here because it is the only approach that produces proof. Section 4.6 defines how learned approaches plug in without taking over the decision.

Adopters also have a build-versus-adopt choice. Open-source and managed AI gateways already proxy requests, route between providers and meter usage. Their routing decision is not specified as a pure function, and they do not record per-request eliminations against a hashed policy that can be replayed. That gap is the reason for this repository. The engine ships as a library with no network dependency, so an adopter already running a gateway can embed the decision logic and evidence format behind it rather than replacing it. Appendix C records the alternatives considered for each major decision.

### 1.3 Who it serves

| User | Job they hire the router for | Before | After |
|---|---|---|---|
| Application engineer | Call models without owning provider choice, fallback or spend tracking | Provider SDKs and fallback logic in each app, no record of what ran | One base URL, optional headers, a decision ID on every response |
| Policy author on a platform team | Decide which models serve which work, and prove the change is safe before it ships | Model choice scattered across repositories, changes untestable | Policy as code with lint, expectation tests and a simulated diff on every pull request |
| Risk or audit reviewer | Confirm restricted data reached only approved models and spend stayed in limits | Manual log searches across applications, often impossible | `router replay` on any decision, a completeness reconciliation and a daily exceptions report |

### 1.4 Who gains and who gives something up

Application teams give up direct choice of model and gain fallback, cost visibility and an audit trail without writing any of it. Risk and finance gain system-produced evidence and chargeback. The platform team takes on a service in the critical path of every model call, with an on-call rotation. Fail-closed defaults trade some availability for control by design: when the router cannot decide or cannot record, no call goes out. Adopters who cannot yet accept that trade can run observe mode (section 5.7) as a reviewed exception with a `review_by` date (section 3.2) while they close the gap.

## 2. Nine principles bind the build

A build batch that conflicts with a principle fails acceptance. Each principle carries a requirement ID used in tests (section 12.3).

**P1. The decision is a pure function.** `decide(attributes, policy, catalog, state) -> decision`. The engine performs no I/O. Clock time, breaker states, budget balances and session pins enter as an explicit `state` snapshot, and that snapshot is written into the decision record, so replay is exact. CI enforces the boundary with an import contract (section 12.4).

**P2. Constraints eliminate, preferences rank.** Hard constraints remove candidates and record a reason code for each removal. Only then does a strategy rank what remains. A preference can never readmit a model a constraint removed.

**P3. Fallback never crosses a constraint.** Retries and failover choose only from the eligible, ranked set computed for that request. An outage is never a reason to send restricted data to a model that was not approved for it.

**P4. Own the meter.** Every call is priced from catalog prices and provider-reported usage. Budget is reserved at worst-case cost before dispatch and settled to actual cost afterwards.

**P5. No evidence, no call.** A durable decision record is written before any request leaves for a model. If that write fails, the request is refused.

**P6. Stay portable.** The core depends on no provider SDK and no single ingress protocol. Providers sit behind adapters. Ingress protocols sit behind adapters that translate into one canonical internal request.

**P7. The router does not read prompts to decide.** Routing uses declared attributes and deterministic measurements such as token counts. Any content-derived signal runs outside the engine and enters as a recorded attribute.

**P8. Callers can narrow, never widen.** Request attributes can make a request more restricted. Entitlements held server-side set the ceiling. A missing data classification defaults to the most restrictive class the tenant holds.

**P9. Observe before enforce.** Any tenant can run in observe mode, where the router decides and records but sends the request to the model the caller asked for. Adoption and policy changes are proven on real traffic before they enforce anything.

## 3. Two configuration files and three contracts define a router

The configuration files are the model catalog and the routing policy. The contracts are the request, the decision record and the cost export. Each has a JSON Schema in `schema/` and a worked, illustrative example in `examples/`. Configuration is YAML, validated against its schema at load and in CI. Every document carries `schema_version`. Appendix A lists every field.

### 3.1 The catalog is the model inventory

The catalog lists every model the router may call, with its provider identifier, regions, residency, context window, capabilities, permitted data classes, price and status. It doubles as the adopter's model inventory for governance, so each entry also carries `owner`, `risk_tier`, `approval_ref` (the adopter's inventory or approval identifier), `assessment_ref` for the provider's third-party assessment and `evaluated_on`.

The router never invents quality. `quality_tier` is set by the adopter from its own evaluations and must cite `quality_evidence`. Quality tier 5 is highest. A model with no evaluation is marked `unevaluated`, which ranks below tier 1 and fails any `min_quality_tier`. Latency tier 1 is fastest. Lint warns when `evaluated_on` is older than `evaluation_staleness_days` [D17]. This lets a first adopter start without an evaluation program while keeping the gap visible.

Prices carry input, output, cache-read and cache-write rates, optional long-context bands, service tier and batch rate, plus `currency`, `effective_date` and `source`. One currency is used per deployment. A catalog with prices in more than one currency does not load.

Entries that point at a Bedrock cross-Region inference profile list every destination Region, because the request may be served in any of them. Entries that point at a Bedrock prompt router list their member models. Their effective data class is the most restrictive across members, their price and context window are the worst case across members, and lint enforces both.

### 3.2 The policy holds tenants, budgets and ordered rules

Tenants carry entitlements (allowed task types, highest data class, residency), budgets, rate limits, enforcement mode (`observe` or `enforce`), fail mode on state-store loss and content-capture setting. Every relaxation of a control, meaning observe mode, fail-open, content capture or disabling the egress firewall, is declared in the policy, so it passes through review as a widening change and appears in the daily exceptions report (section 8.3). An observe-mode declaration carries a required `review_by` date, and lint fails once it has passed, so observe mode stays an adoption step. The egress firewall exception is a deployment-level setting, because the firewall protects every tenant at once.

Data classes are declared once, in `defaults.data_classes`, ordered from least to most sensitive. "Above" and "most restrictive" use that order.

Rules are evaluated in order, first match wins. A rule matches on task type, data class, tenant, a token-estimate range and declared custom attributes. It names ordered candidates, a strategy (`ordered`, `cheapest_eligible`, `lowest_latency_eligible`, `highest_quality_within_cost`), optional constraints (cost ceiling, quality floor, required capabilities; a latency ceiling is reserved until an ADR assigns it a reason code), session affinity and fallback settings. A policy must end with a catch-all rule, so no request falls through to undefined behavior.

Budgets carry a period, a limit, a warning threshold and an exhaustion action. The action is `reject` or `downgrade` to a named rule with an `overage_limit`, after which the tenant is rejected, so spend after exhaustion is always capped. The binding budget is the one with the least remaining. When it is exhausted and set to downgrade, the request is decided again under the downgrade rule against the remaining overage, and the record marks it `downgraded`. The matched rule's required capabilities and quality floor still apply, overage spend also counts against every other budget, and if the downgrade cannot serve the request the original budget refusal stands. A downgrade never relaxes any other constraint.

Custom attributes are declared with their allowed values and a source. `caller` attributes come from any authenticated caller. `attested` attributes are accepted only from callers holding an attester credential, for example a classifier service. Neither kind can set data class or residency, which come only from the request's classification header capped by entitlements.

### 3.3 The request contract keeps the body provider-neutral

Callers send a standard request body through an ingress adapter. Version 1 ships the OpenAI-compatible Chat Completions adapter. A Responses API adapter follows in a later release, and both translate into the same canonical request (section 5.2). Routing attributes travel in headers, whose names are case-insensitive.

| Header | Meaning |
|---|---|
| `X-Route-Task` | Task type. Defaults to `chat` |
| `X-Route-Data-Class` | Data classification. Defaults to the tenant's most restrictive class (P8) |
| `X-Route-Session` | Optional session key for affinity across a multi-turn or agent loop (section 4.4) |
| `X-Route-Attr-<name>` | A declared custom attribute. Undeclared names are refused with 400 `E_UNDECLARED_ATTRIBUTE` |
| `X-Route-Dry-Run` | Returns the explain output without dispatching |
| `X-Route-Version` | Contract version the caller expects |

The body's `model` field is a hint with defined behavior. If it names an eligible catalog ID, the `ordered` strategy places it first when no session pin applies (section 4.4). If it names an eliminated catalog ID, the request proceeds with the ranked set and the response reports the elimination. An unknown name, or one the matched rule does not list, is ignored and reported. The router never routes outside the matched rule. The response's `X-Route-Model` header is always authoritative. The body's structure, never its content, adds required capabilities: a stream needs `streaming`, tools need `tools`, a JSON response format needs `json_mode` and an image needs `vision` (ADR 0014). The decision record marks each attribute as `supplied`, `defaulted` or `capped`, so an engineer sees exactly why a request routed as it did.

### 3.4 The decision record is written twice

Every request produces a decision record before dispatch and an outcome record after it, linked by `decision_id`. Rejected requests produce a decision record only. If the outcome write fails after dispatch, the response is still returned and `router verify` reports the decision as having no outcome. Prompt and completion text are excluded by default [D9].

The decision record holds the tenant, the normalized attributes with their provenance, the attester for each attested value, `policy_sha256`, `catalog_sha256`, `config_provenance` (commit, pull request and approvers), the request block (routing headers as received, estimated input tokens, `max_tokens`, model hint and attester), the state snapshot with everything the engine read from shared state, the matched rule, every elimination with its code, the ranked list, the budget reservation and the W3C `trace_id` and `span_id`. The router accepts a caller's `traceparent` header, records the caller's trace id with the router's own span id, and sends providers a `traceparent` naming the router's span. An invalid header starts a new trace and is never a reason to refuse (ADR 0018). The Bedrock adapter does not yet forward it, because the AWS SDK takes no per-call headers. The outcome record holds each attempt with its outcome, latency, usage and cost, the model that served the request, the model the provider reports as having served it, the settled cost and the released reservation.

The durable commit point for P5 is a synced append to the task's buffer on EFS. A background flusher copies records in batches to the S3 evidence bucket, where Object Lock holds them. Each record carries `writer_id`, `chain_epoch`, a sequence number, the previous record's hash and its own hash. A missing sequence number shows as a gap. Writers publish chain-head manifests to the Object Lock bucket every minute, so a truncated tail or a rewritten chain is detectable against an immutable anchor.

### 3.5 The cost export follows FOCUS 1.5

The router exports a daily cost file per tenant, model and attribution attribute. FOCUS 1.5, ratified December 3, 2026, defines AI model billing properties for model identity and token direction and caching. The export maps each record to those properties and documents the mapping in `schema/`. Failed attempts that billed are exported as their own fallback-cost line. The router's own fixed run cost, plus the people cost the adopter declares (FTE times a loaded rate), can be allocated to tenants by request share, so showback is fully loaded.

## 4. The engine eliminates, ranks, dispatches and records, in that order

Constraints remove, strategy ranks, and fallback never leaves the eligible set.

```mermaid
flowchart LR
  A[Request] --> B[Authenticate and resolve tenant]
  B --> C[Normalize attributes and cap at entitlements]
  C --> D[Estimate tokens]
  D --> E[Match first rule]
  E --> F[Hard filters, one reason code per elimination]
  F --> G{Any eligible?}
  G -- no --> H[Refuse with reasons]
  G -- yes --> I[Rank by strategy, tie-break on id]
  I --> J[Reserve budget]
  J --> K[Write decision record]
  K --> L[Dispatch, fallback within ranked set]
  L --> M[Settle cost, write outcome record]
```

### 4.1 Twelve steps, and no step can readmit an eliminated model

1. Authenticate the caller and resolve the tenant.
2. Normalize attributes and check entitlements. Apply defaults, recording provenance for each. A data class above the tenant's `max_data_class`, a task type outside its `task_types`, or an attested attribute from a caller without an attester credential is refused with 400 `E_ENTITLEMENT`. A class is never capped downward, because that would send data to models approved for a lower class.
3. Estimate tokens. Count input tokens with a deterministic tokenizer per model family. Take `max_tokens` from the request, or the policy `max_output_tokens` when absent, and cap it at the policy limit, marking it `capped` when it was. For each model, worst-case output is the smaller of that value and the model's `max_output_tokens`. Worst-case cost is input tokens at the uncached input rate plus worst-case output at the output rate, using a long-context band's rates when the input exceeds its threshold. The context check is input plus worst-case output.
4. Match the first rule.
5. Build the candidate set from the rule, placing any session pin first (section 4.4).
6. Apply hard filters in the fixed order of Appendix B, recording one reason code per elimination. `E_BUDGET` here compares each candidate's worst-case cost with the balance in the snapshot.
7. Rank survivors. An eligible session pin ranks first, and the rule's strategy orders the rest: `ordered` keeps candidate order, `cheapest_eligible` sorts by worst-case cost ascending, `lowest_latency_eligible` by latency tier ascending, and `highest_quality_within_cost` by quality tier descending. Ties break on catalog `id` in lexical order.
8. If nothing survives, refuse. If no candidate passed the policy filters (`E_STATUS` through `E_QUALITY_FLOOR`), the status is 422 `E_NO_ELIGIBLE`. If candidates passed them and every one then failed only on `E_BUDGET`, it is 402 `E_BUDGET`. Otherwise runtime state removed them, and it is a retryable 503 `E_ALL_UNAVAILABLE`. Appendix B defines the body.
9. Reserve against the tenant budget with a conditional write. The hold is the highest worst-case cost in the ranked set multiplied by `max_attempts`, so fallback and billed failures stay inside it. If the write fails, refuse with `E_BUDGET`.
10. Append the decision record to the EFS buffer and sync it. If the append fails, release the reservation and refuse (P5).
11. Dispatch to the first ranked model under the retry rules in section 6.4.
12. Settle cost from reported usage, release the unused reservation, write the outcome record and return the response with `X-Route-Decision-Id` and `X-Route-Model`.

### 4.2 Reservation makes budgets hold under concurrency

Checking a balance and debiting after the call lets concurrent requests overspend together. The router instead places a hold with a DynamoDB conditional write before dispatch, sized as in step 9, then converts the hold to actual cost and releases the remainder. A hold that is never settled, for example after a task crash, expires after the request's total deadline plus a margin. If no outcome record exists by then, the router settles at the full hold, writes a synthesized outcome record with `outcome: unknown`, and trues the charge up from the daily reconciliation in section 8.4. A call that may have billed is never left uncharged.

### 4.3 Shared and local state are explicit

Budgets, reservations, rate counters and session pins live in the shared state store with strongly consistent reads. Circuit breakers are local to each task, so breaker state can differ briefly between tasks. Either way, the state used is in the snapshot, so replay stays exact.

### 4.4 Session affinity keeps agent loops on one model

Agent and multi-turn clients send many requests that share tool-call history and prompt caches. Re-deciding each turn could switch provider mid-loop, breaking cache reuse and tool-call format. `affinity` takes `none`, the default, or `sticky_until_ineligible`. With the latter and `X-Route-Session` set, the first decision pins the catalog ID that actually served the request, so a fallback on the first turn pins the fallback model. For a prompt-router target the pin is the router's catalog ID, never the member model the provider reports. An eligible pin outranks the body `model` hint, and the hint applies only when there is no pin. Pins are keyed by tenant and session key and expire when the snapshot clock is more than `defaults.session_idle_seconds` past the pin's last use. A pin to a model the matched rule does not list is dropped as broken and never readmitted, and under `affinity: none` pins are neither read nor written. The pin enters later decisions through the state snapshot and ranks first while eligible. Affinity never overrides a constraint. If the pinned model becomes ineligible, the record carries the reason code and `affinity_broken: true`.

### 4.5 Lint, test and simulate gate every policy change

`router lint` is deterministic and runs in CI. It fails on schema violations, a missing catch-all, a rule shadowed by an earlier rule, unknown candidate IDs, rules whose candidates can never be eligible, duplicate fallbacks, stale or unsourced prices (threshold [D6]), quality tiers without evidence, catalog entries missing `owner`, `risk_tier` or `approval_ref`, prompt-router entries whose declared limits are not the worst case of their members, and global cross-Region profiles for any tenant with residency set. It warns on single-candidate rules, unreferenced models and any rule whose eligible set for a data class depends on a single provider.

`router diff` classifies each change between two versions as widening (more models eligible for any tenant and data class, residency or entitlement widened, budget raised, or any relaxation in section 3.2), narrowing or preference-only. A change the classifier cannot classify is treated as widening. Section 8.2 sets review requirements by class.

`router test` runs adopter-written expectation fixtures, each stating attributes in and the rule and ranked list expected out. `router simulate` replays historical decision records against a candidate policy and reports every request whose rule or model would change and the counterfactual cost, as a diff suitable for a pull request comment. `router simulate --block-provider <id>` reports every request that would have no eligible model if that provider were removed, and the cost change, which gives an adopter evidence for its exit plan.

### 4.6 Learned routing plugs in at two points

A learned router as a target. A catalog entry may point at a Bedrock prompt router. The policy decides that the request may go to it, the prompt router picks a member model, and the outcome record captures the model the provider reports. The record marks `delegated_selection: true`, so an auditor sees exactly where determinism ended. A reported model outside the declared members fails the request and raises an alarm. Bedrock's documentation notes that its router is optimized for English prompts and depends on its training data, which is why it stays inside the policy boundary.

A learned signal as an input. A classifier may run before the router and supply an `attested` attribute such as complexity. Rules match on it like any attribute, and the value is recorded, so replay is exact even though the classifier is not deterministic. In both patterns the learned component advises inside the boundary, the policy decides, and the record proves it.

## 5. The reference deployment runs inside a private network and generates its own permissions

### 5.1 Four parties touch the router, and only a reviewed policy change can widen what it does

```mermaid
flowchart LR
  CALL[Application or agent] -->|requests| R[Model router]
  AUTH[Policy author] -->|pull request| CI[CI: lint, test, simulate, review]
  CI -->|pinned hash| R
  OPS[Platform operator] -->|kill switch, narrow only| CP[(Control-plane table)]
  CP -->|read only| R
  R -->|calls| PROV[Model providers]
  R -->|records| EVID[(Evidence store)]
  AUD[Risk reviewer or auditor] -->|replay, reconciliation| EVID
```

### 5.2 The engine and meter perform no I/O, and everything else is an adapter

```mermaid
flowchart TB
  subgraph Callers
    APP[Application or agent]
  end
  subgraph Router[Router task on ECS Fargate]
    IN[Ingress adapters] --> ENG[Decision engine and meter, pure]
    ENG --> ST[State provider]
    ENG --> EV[Evidence writer]
    ENG --> AD[Provider adapters]
  end
  APP --> ALB[Internal load balancer] --> IN
  ST --> DDB[(DynamoDB request state)]
  ST --> CP[(Control-plane table, read only)]
  EV -->|synced append| EFS[(EFS buffer)]
  EFS -->|batched flush| S3[(S3 Object Lock)]
  AD --> BR[Bedrock Runtime via VPC endpoint]
  AD --> EG[Egress allowlist] --> TP[Third-party provider]
```

| Component | Responsibility | I/O |
|---|---|---|
| Ingress adapters | Chat Completions in v1, translate to the canonical request, auth, streaming | Network |
| Decision engine | `decide()`, lint, explain, test, simulate | None |
| Meter | Token estimation, pricing, reconciliation | None |
| State provider | Reservations, rate counters, session pins, breaker snapshot, clock, control-plane entries | DynamoDB (request state read-write, control plane read-only) |
| Provider adapters | Bedrock Converse, OpenAI-compatible, scripted fake | Network |
| Evidence writer | Two-phase chained records, durable buffer, chain-head manifests | S3, EFS |
| Config loader | Loads policy and catalog by pinned hash, keeps last known good | S3 or bundle |
| Telemetry | Traces and metrics using the OpenTelemetry GenAI conventions, derived from each request after it is recorded, sent off the request path and dropped rather than waited for when its queue is full | OTLP/HTTP |

The engine and meter import nothing that performs I/O, which is what lets an adopter embed them behind an existing gateway. The OpenTelemetry GenAI conventions are still at Development status, so attribute names are isolated in one module.

### 5.3 One request, start to finish

```mermaid
sequenceDiagram
  participant C as Caller
  participant R as Router
  participant S as State store
  participant E as Evidence
  participant P as Provider
  C->>R: request with headers
  R->>S: read snapshot
  R->>R: decide()
  R->>S: reserve worst-case cost
  R->>E: append and sync decision record (EFS)
  R->>P: dispatch attempt 1
  P-->>R: throttled
  R->>P: dispatch attempt 2 (next ranked)
  P-->>R: response and usage
  R->>S: settle and release
  R->>E: write outcome record
  R-->>C: response, decision id, model
```

### 5.4 The AWS reference deployment

Compute is ECS on Fargate behind an internal Application Load Balancer, in private subnets across at least two Availability Zones, with target-tracking autoscaling on CPU and request count [D2]. The service is statically stable: the minimum task count is set so the tasks in any one zone carry the default load-test rate alone, so losing a zone needs no scale-out. Streaming responses and long generations do not suit request-time limits on Lambda, so a Lambda variant is deferred.

Bedrock traffic, S3 and DynamoDB stay off the internet through VPC endpoints: gateway endpoints for S3 and DynamoDB, and interface endpoints for Bedrock Runtime, Secrets Manager, CloudWatch Logs, ECR and KMS. A deployment whose catalog lists only Bedrock models has no internet egress at all. When the catalog includes a third-party provider, egress runs through a NAT gateway and AWS Network Firewall, with a domain allowlist Terraform generates from the catalog. The firewall is on by default in that case. Turning it off is a deployment-level exception (`egress_firewall: exception` with an approval reference) that appears once in the exceptions report, and a CI check fails unless the exception carries an approval.

The task role may invoke only what the catalog lists. For geographic cross-Region inference profiles, Terraform grants the profile and the model in every destination Region, conditioned on the profile ARN. For global profiles it grants the profile and the Region-less foundation-model ARN, and lint refuses global profiles for tenants with residency set. Acceptance compares the generated permissions against the ARN set derived from the catalog, so the catalog and IAM cannot drift.

Request state (reservations, rate counters, session pins, buffer leases) lives in one DynamoDB table on on-demand capacity. Control-plane state (tenant key hashes, revocations, kill-switch entries) lives in a separate table that the task role can read and cannot write. Only the platform operator role writes it, and CloudTrail data events log every write. Evidence lives in an S3 bucket with versioning and Object Lock in compliance mode, with retention set by variable [D10] and a customer-managed KMS key. Captured content, where a tenant enables it, goes to a separate bucket with its own key and retention, because compliance-mode locks would otherwise block deletion owed under privacy obligations. The evidence buffer sits on EFS, encrypted at rest, behind an access point restricted to the task role, so records survive task replacement. The file system uses elastic throughput, because bursting mode ties throughput to stored size and a small buffer would exhaust its credits under sustained synced writes. A replacement task claims an orphaned buffer through a lease in the state store and flushes it under the original `writer_id` and `chain_epoch`. The lease carries a fencing token. A writer checks its token before every append and stops once it no longer holds the lease. The claimant flushes only after the lease has expired by more than the maximum append time, and a duplicate sequence number raises the chain-gap alarm. Third-party keys sit in Secrets Manager and refresh on a 15-minute cache, so rotation needs no restart. An AWS Distro for OpenTelemetry collector runs as a sidecar. AWS WAF is optional for adopters who expose the router beyond their VPC.

Terraform is organized as modules (`network`, `router_service`, `state_store`, `control_plane`, `evidence_store`, `egress`, `observability`, `resilience`) composed by an example root in `infra/examples/`. Every sizing, retention and naming choice is a variable with a documented default, and bring-your-own VPC is supported.

### 5.5 Deployments roll back on their own

Router image deployments use the ECS deployment circuit breaker and ECS deployment alarms on the burn-rate alarms, both with rollback enabled. A new policy hash deploys to one task first in canary. The canary must run for a minimum bake time and request count, both variables, and passes only if every decision that differs from the current policy is one that `router simulate` predicted for that change. Anything else rolls back.

### 5.6 What locks in and what stays reversible

The schemas and the decision record format are expensive to change, because adopters build policies and audits on them. Both are versioned, and a breaking change needs an ADR, a migration note and support for the previous version for one minor release. Ingress protocols, providers, the runtime and the state store sit behind interfaces and can change without touching policies.

### 5.7 Adoption runs observe first

A tenant in `observe` mode gets full decisions and records, and its request goes to the catalog model the caller named in the body's `model` field. Observe mode relaxes routing only: entitlement refusals, the kill switch, catalog blocks and rate limits still apply, and nothing is reserved, though spend is charged (ADR 0014). Observe mode is time-boxed by the `review_by` date in its declaration (section 3.2). The record shows what enforcement would have done. Teams move to `enforce` by a reviewed policy change, and moving back is the same change reversed. The engine can also run embedded as a library for adopters who keep their existing gateway.

## 6. The router fails closed and never relaxes a constraint to stay up

### 6.1 Service level objectives

The router adds under 25 ms at p99 and answers for both its own availability and what callers experience [D7].

| SLI | Objective |
|---|---|
| Router availability: share of requests not failed by the router itself | 99.9 percent over a rolling 28 days |
| Routed success per tenant and task type, end to end, broken down by reason code | Reported, with targets set per adopter |
| Router-added latency, from the ingress handler receiving the request to first dispatch, including authentication, parsing, state reads, the reservation and the synced EFS append (ADR 0018) | p99 under 25 ms |

Replay fidelity is an invariant, not an objective. Any sampled record that fails to replay raises an alarm and is treated as a defect.

### 6.2 Error budget policy

Alerts use multiwindow burn rates, a fast pair (1 hour and 5 minutes) and a slow pair (6 hours and 30 minutes), following the Google SRE Workbook. At 50 percent of the budget consumed in a window, non-urgent policy changes pause. At 100 percent, all router and policy deployments freeze except fixes for the cause, until the budget recovers.

### 6.3 Every failure ends in a refusal or a recorded fallback, never a relaxed constraint

| Failure | Designed response |
|---|---|
| One provider times out or throttles | Next eligible model, within the retry rules below |
| Every eligible model unavailable | 503 with reason codes and `Retry-After`. No constraint is relaxed |
| Mid-stream provider failure | Stream ends with an error event. No retry after the first token |
| State store unavailable | Fail closed by default [D8]. A tenant may declare fail-open with a local per-task cap, and the exceptions report lists it |
| S3 evidence bucket unavailable | The EFS buffer grows, sized for 30 minutes of peak traffic, and flushes when S3 returns. When the buffer is full, refuse (P5) |
| EFS unavailable | Refuse every request (P5) |
| Control-plane table unreachable | Tasks keep the last entries they read for at most 60 seconds, a variable, then refuse every request. Fail-open never applies to credentials, revocations or kill-switch entries. An alarm fires on the first failed refresh |
| Task killed with buffered records | A replacement task claims the buffer by lease and flushes it under the original chain |
| Task crashes after dispatch | The hold expires and settles in full with an `unknown` outcome record, trued up by reconciliation (section 4.2) |
| Invalid config pushed | Rejected at load. Last known good stays active and an alarm fires |
| Prices stale | Lint fails in CI. At runtime the router serves and flags `price_stale` |
| Provider reports a model outside the catalog | Request fails and an alarm fires |

Recovery objectives for the reference deployment are an RTO of 15 minutes for a lost Availability Zone, absorbed by the remaining zone without scale-out, and zero data loss for written evidence, since records are written durably before dispatch [D14]. An AWS Fault Injection Service template in `infra/` stops every task in one zone under load, and adopters run it each release. The router's availability cannot exceed that of DynamoDB, S3 and EFS in the Region, and adopters needing more add a second Region, which is out of scope for v1.

### 6.4 Retries have a deadline and a budget

Each request has a `total_deadline_ms` and, for streams, a time-to-first-token timeout. Attempts use exponential backoff with jitter, honor provider `Retry-After`, and stop when the deadline would be exceeded. Each tenant has a retry budget, capping retries at a fraction of its traffic, so a regional throttling event does not shift a storm onto the next provider. Breakers are per model per task, open on an error rate over a sliding window, and probe in half-open state with a single request. All of these are policy parameters with documented defaults, listed in ADR 0014. After the first streamed token nothing is retried, and a dropped or abandoned stream is charged at the attempt's worst case.

### 6.5 Operating the router

The adopter's platform team owns the service and its SLOs. `docs/operations/` holds one runbook per failure mode, each linked from its alarm. Required alarms: burn rate, fallback rate, breaker opens, evidence buffer depth, age of the oldest buffered record, control-plane refresh age, state-store latency, chain gaps, `price_stale` count, unknown provider-reported models and the detections in section 7.2. A scheduled job refreshes prices from provider sources and opens a pull request when they change, so staleness never becomes recurring manual work.

## 7. No threat is answered by trusting the caller

### 7.1 Each threat maps to a control that holds without trusting the caller

The table covers conventional threats, the OWASP Top 10 for LLM Applications (2025) and the risks in the OWASP Top 10 for Agentic Applications for 2026 that bear on a component brokering agent traffic. Each row is marked controlled (the router prevents it), recorded (the router detects or evidences it) or passed through (outside the router, stated so callers know). Appendix D holds the full model with attack paths and residual risks.

| Threat | Control | Status |
|---|---|---|
| Caller claims a lower data class to reach a cheaper model | Classes cap at entitlements, the default is most restrictive, and hard filters cannot be ranked around | Controlled |
| Caller steers routing with custom attributes | Data class and residency never come from custom attributes. `attested` attributes require an attester credential (section 7.3) | Controlled |
| Downgrade during an outage | Fallback stays inside the eligible set | Controlled |
| Unbounded consumption (LLM10:2025) | Reservations, rate limits, retry budgets, request size limit, `max_tokens` cap | Controlled |
| Prompt and completion leakage | Evidence holds hashes and metadata. Content capture is a reviewed widening change, stored in a separate bucket under its own key with S3 data-event logging | Controlled |
| Identity and privilege abuse (ASI03) | Router role scoped to catalog ARNs. Tenant credentials expire. The router never forwards a caller's credentials to a provider | Controlled |
| Agentic supply chain (ASI04): an unapproved model or provider endpoint enters the path | Catalog entries need `approval_ref` and governance review. IAM and the egress allowlist are generated from the catalog | Controlled |
| Cascading failures (ASI08) | Retry budgets, breakers, deadlines and fail-closed behavior stop one provider's failure from spreading | Controlled |
| Goal hijack and tool misuse (ASI01, ASI02) | Tool calls and model output pass through unmodified and are untrusted input for the caller | Passed through |
| Rogue agents (ASI10) | Out of scope. Per-tenant refusal and spend anomalies are recorded and alarmed | Passed through, recorded |
| Provider key exposure | Secrets Manager, role scoped to the secret, redaction in logs | Controlled |
| Policy or catalog tampering | Only the deploy pipeline role can write config or set the pinned hash. Every record carries both hashes and their provenance | Controlled, recorded |
| Kill-switch or credential tampering by a compromised task | Control-plane table is read-only to the task role. Every write is logged, and a write with no recorded activation raises a detection | Controlled, recorded |
| Evidence tampering or truncation | Sequence numbers, minute-level chain-head manifests in Object Lock, a separate writer role | Recorded |
| Catalog boundary probing through refusals | Refusals list codes only for candidates within the tenant's entitlement. Full detail is available through `explain` to policy authors | Controlled |
| Compromised task reaching the internet | No egress for Bedrock-only catalogs. Otherwise the firewall allowlist, on by default | Controlled |
| Dependency or image compromise | Locked dependencies, SBOM, signed images with SLSA provenance verified at deploy | Controlled |

### 7.2 Detection and a kill switch

Detections fire on authentication failure spikes, control-plane writes with no recorded activation, per-tenant spikes in `E_DATA_CLASS` or `E_RESIDENCY`, observe-mode requests the filters would have refused, provider-reported model mismatches, chain gaps, config hash changes outside a deployment and budget burn anomalies. A kill switch disables a tenant, blocks a model or revokes a credential by a write to the control-plane table, without a deploy. Tasks re-read that table every 10 seconds, so an activation takes effect within 10 seconds. If the table is unreachable, tasks refuse all requests after the 60-second cache limit in section 6.3. Every activation writes a record, and a follow-up policy change makes it permanent or reverses it.

### 7.3 Credentials

In-AWS callers authenticate with SigV4. Others use per-tenant API keys with a scanner-detectable prefix, stored as hashes, with a mandatory expiry (default 90 days) and two concurrent keys per tenant for rotation. An attester credential is a distinct credential bound in the policy to named attributes, presented in the `X-Attester-Key` header. Granting one is a widening change, it expires like a tenant key, and the decision record names the attester for each attested value. Agent identity, delegated authority and request signing are out of scope.

## 8. Every call traces back to a reviewed change and an accountable owner

### 8.1 Roles

| Role | Line | Owns |
|---|---|---|
| Model governance approver | First line, AI risk owner | Catalog entries, data-class permissions, approval references |
| Policy owner | First line, platform team | Rules, tenants, budgets |
| Platform operator | First line, platform team | The deployment, SLOs, runbooks, kill switch |
| Risk reviewer | Second line | Challenges data-class mappings and every declared relaxation (observe mode, fail-open, content capture, egress firewall off) |
| Internal audit | Third line | Verifies replay, chain integrity and reconciliation |
| Repository maintainer | This project | Code, schemas, ADR approval, releases |

`CODEOWNERS` in the example layout maps `catalog/` to the governance approver group and `policy/` to the policy owner group. The router itself is a preventive control in the critical path, and adopters inventory and tier it as one.

### 8.2 Change review is tiered by what a change widens

| Change class | Review |
|---|---|
| Widening: more models eligible for any tenant and data class, residency or entitlement widened, budget raised, or a relaxation (observe mode, fail-open, content capture, or the deployment-wide egress firewall exception), or any change the classifier cannot classify | Two approvers including the owning group for the file, plus an attached `simulate` report |
| Narrowing | One approver from the owning group, plus the `simulate` report |
| Preference-only, prices, ordering | One approver, plus the `simulate` report |

The classification comes from `router diff`, so it is mechanical. The example repository settings require code-owner review on the main branch, do not count the author as an approver, and dismiss earlier approvals when new commits arrive. Every merge produces a new hash, and every decision record carries the commit, pull request and approvers behind it.

### 8.3 Controls map to system-produced evidence

This mapping shows what evidence the router produces. It does not attest that any deployment satisfies a regulation, and adopters own that determination.

| Control objective | Enforcement | Evidence |
|---|---|---|
| Only approved models are used | Catalog status, generated IAM, deny policy for other roles | Catalog hash per decision, applied IAM state, reconciliation report |
| Restricted data reaches only approved models | Data-class and residency filters, in enforce mode | Elimination codes per decision. For observe-mode tenants, the daily exceptions report counts each request the filters would have refused for `E_DATA_CLASS` or `E_RESIDENCY`, and each one raises a detection |
| Spend stays within approved limits | Reservations and settlement | Reservation and settlement per decision, daily cost export |
| Routing changes are reviewed | Tiered review, pipeline-only config writes | Config provenance per decision |
| Decisions are explainable after the fact | Pure engine | `router replay` output |
| Every model call is recorded | Two-phase records, reconciliation | Chain manifests, reconciliation report |
| Exceptions are visible | Exceptions declared in policy | Daily exceptions report, consumed by the risk reviewer |
| Provider concentration is known | Single-provider lint warning | `simulate --block-provider` report |

### 8.4 Completeness depends on the router being the only path

Applications that call Bedrock or a provider directly bypass every control here. Making the router the only path to model access is an adopter prerequisite. The repository ships an example IAM deny policy for roles other than the router's, and a daily reconciliation that matches decision records against provider-side usage (Bedrock invocation logs and CloudTrail, provider usage exports) and reports any unmatched call.

### 8.5 Regulatory position, as of December 13, 2026

The router is deterministic logic. It makes no predictions and is governed as a configuration-driven control. The models it routes to are governed by the adopter's AI risk framework. In the US banking context, SR 26-2 and OCC Bulletin 2026-13 (April 17, 2026) replaced SR 11-7, are non-binding guidance, and place generative and agentic AI outside their scope, to be handled under the firm's broader risk management. The agencies' planned request for information on AI had not been published as of this date. The NIST AI Risk Management Framework 1.0 and its generative AI profile, NIST AI 600-1, are the reference structure. NIST released a draft successor, SP 2400-101 (SI RMF 2.0), on December 9, 2026, with comments due February 8, 2027. `docs/nist-ai-rmf-mapping.md` maps each control above to the GOVERN, MAP, MEASURE and MANAGE functions, and will be remapped when the successor is final.

## 9. The router measures cost, reserves budget and makes no savings claim

### 9.1 Unit economics

Cost per request is input tokens times the input rate (split by cache hit), plus output tokens times the output rate, plus the cost of any billed failed attempts, plus the router's own overhead. The router reports this per request, tenant, task type, model and any declared attribution attribute such as `cost_center` or `use_case`, so an adopter can compute cost per unit of its own outcome.

No hard benefit is claimed. The soft benefits are reviewer time per evidence request (section 11.1, first row) and spend held within approved limits, each owned by the adopter's risk and finance owners.

### 9.2 The router's own cost, fixed and variable

Illustrative estimate for the reference deployment in one US Region, from AWS list prices as understood in December 2026, to be verified against the AWS Pricing Calculator in batch 5 [D11]. Appendix E shows the line items.

| | Monthly |
|---|---|
| Fixed: two Fargate tasks (1 vCPU, 2 GB), internal ALB, interface endpoints in two zones, KMS, CloudWatch, EFS | about $200 to $240 |
| Fixed, only with third-party providers: the egress firewall, on by default, in two zones. Its pricing covers the NAT gateway | about $580. The NAT gateway costs about $35 only when the firewall is off by declared exception |
| Variable: DynamoDB requests (three standard writes of 1 KB or less and two reads), batched S3 writes, log ingestion | about $2.50 to $3.50 per million requests, plus evidence storage growth over retention. With third-party providers, firewall data processing adds about $0.65 per million requests at about 10 KB each, plus internet data transfer |
| Semi-fixed, people: on-call rotation, policy review and model evaluation | Stated by the adopter in FTE. Not priced here, and included in fully loaded showback (section 3.5) |

Overhead per request falls with volume. Against an illustrative model spend of $0.0135 per request (2,000 input and 500 output tokens at $3 and $15 per million), router overhead for a Bedrock-only deployment is about 15 to 18 percent of model spend at 100,000 requests a month, about 1.5 to 1.8 percent at one million and under 0.5 percent at ten million with up to eight tasks. These figures exclude NAT, the firewall and people cost. At low volume the fixed cost dominates, which is why the engine also ships as an embeddable library.

### 9.3 Output tokens move cost most, and volume moves only overhead

For the illustrative request above, a 25 percent change in each driver moves cost per request as follows. Output tokens: about 14 percent. Input tokens: about 11 percent. Price per million tokens: 25 percent. Cache hit rate rising from 0 to 25 percent of input: about 10 percent lower on providers that discount cached reads by 90 percent, before any cache-write premium, which on some providers is 1.25 times the input rate on the tokens written. Fallback rate: at a 2 percent billed-failure rate, a 25 percent rise moves cost per request by about 0.5 percent, reported as its own export line. Requests per month: moves router overhead per request inversely, with no effect on model spend.

### 9.4 Simulation, with its limits stated

`router simulate` reports counterfactual cost for a candidate policy. Requests whose decision does not change keep their recorded cost. Because tokenizers and output lengths differ by model family, a move across families applies a declared conversion factor, 0.8 to 1.25 by default, and reports a low and high range. `--block-provider` shows which requests could no longer be served if one provider were removed. It says in its output that quality impact is outside what the router can measure. The repository makes no savings claim. Adopters evaluate a change on their own traffic.

## 10. Engineers adopt it by changing a base URL and adding headers when they need more

### 10.1 The calling engineer

What the calling team gets is provider fallback, per-team cost visibility and an audit trail, with no change to request bodies. With no headers, a request gets the catch-all rule and the tenant's most restrictive data class, which is correct but may offer fewer models. Differentiated routing needs the task and data-class headers.

Migration is a base URL change plus `default_headers` in the SDK client. `docs/migration.md` lists what changes in responses and the translation gaps between the Chat Completions ingress and Bedrock Converse for tools, JSON mode and streaming. Batch 6 acceptance includes migrating one sample application by configuration change only.

`router records --tenant` and a per-tenant CloudWatch dashboard let a team see its own decisions and spend without browsing the evidence bucket. `router records --summary` reports how often each attribute was supplied, defaulted or capped, which is the header rate the R2 gate reads.

### 10.2 The policy author

Policy authors work in a repository with `router lint`, `router test` and `router simulate` in CI. Every pull request gets a simulated decision diff as a comment and a change classification that sets its review tier. `router explain` runs against local files with `--policy` and `--catalog`, or against a deployment with `--endpoint`, and the `X-Route-Dry-Run` header gives the same answer over HTTP.

### 10.3 Errors work with stock SDKs

Stock OpenAI SDKs retry some status codes automatically, so the router never marks an outcome retryable when a retry cannot succeed. Appendix B defines the full contract. Budget exhaustion returns 402 and is not retryable. Rate limiting returns 429 with `Retry-After`. No eligible model returns 422. All providers down returns 503 with `Retry-After`. Bodies use the standard error envelope (`error.type`, `error.code`, `error.message`) with the reason codes nested inside, so SDK exceptions surface them. Each client retry is a new request with its own decision, reservation and record. Stock SDKs retry 503 and 504 up to twice by default, so the worst case is three billed attempts per logical request. Because the router already retries and falls back inside its deadline (section 6.4), `docs/migration.md` recommends `max_retries` of 0 or 1 for callers behind it.

### 10.4 Measures and feedback

Developer experience is measured: time to first routed request (timed in CI on a clean clone), refusals per reason code and tenant, time from a refusal to a successful request, policy pull request cycle time, and lint false-positive reports. Issue templates cover "refused and I don't know why" and "lint was wrong", triaged every release. The fake adapter supports scripted faults per model (timeout, throttle, server error, mid-stream cut) so engineers can test their own fallback handling locally.

## 11. Adoption and evidence decide whether the work continues

### 11.1 Outcome measures

| Outcome | Baseline | Target |
|---|---|---|
| Time for a reviewer to answer which model served a request and under which rule | Manual log search across applications | One command, under one minute |
| Share of an adopter's model calls carrying a decision record | 0 | Set by adopter, measured by reconciliation |
| Time from clone to a lint-clean policy over the adopter's own catalog | None | Under one day [D15] |
| Time from clone to a first routed request and record | None | Under 15 minutes [D12] |
| External adoption signal: issues or pull requests from people other than the maintainer | 0 | At least three within 90 days of R1 [D16] |

### 11.2 Flow measures

| Measure | Target |
|---|---|
| Replay mismatch rate | Zero. Any mismatch is a top-priority defect |
| Rework rate: commits that reopen an earlier batch's acceptance criteria | Under 10 percent of commits per batch [D18] |
| Policy change lead time, pull request to full rollout | Adopter-set, from their own baseline after 30 days in observe mode |
| Policy change failure rate: canaries rolled back | Adopter-set, on the same basis |

### 11.3 Riskiest assumptions and their tests

| Assumption | Type | Cheapest test | By |
|---|---|---|---|
| Callers will set task and data-class headers correctly | Usability | Observe-mode records on the sample app show defaulted versus supplied rates | Batch 6 |
| Adopters can populate quality tiers | Viability | `unevaluated` tier lets them start, and the walkthrough below tests whether that is acceptable | Batch 1 |
| Practitioners can author a policy from the docs alone | Usability | Two or three outside practitioners author a policy for their own case from batch 1 schemas | Batch 1 |
| A replayable decision is worth adopting over an existing gateway | Value | Library-only R1, plus the adoption signal above | R1 plus 90 days |

## 12. The repository enforces its own rules in CI, from purity to provenance

### 12.1 Layout

```
FRAMEWORK.md        this document
AGENTS.md           build instructions: principles, reason codes, test rules, acceptance commands
README.md           what it is, quickstart, links
schema/             JSON Schemas for catalog, policy, request, decision, outcome, cost export
examples/           sample catalogs and policies, labeled illustrative
src/model_router/   engine, meter, lint, adapters, ingress, server, evidence, cli
tests/              unit, property, golden fixtures, replay, fault injection, docs structure
scripts/            the timed quickstart, the load test and the sample trace
Dockerfile          the local gateway image, with compose.yaml
infra/modules/      Terraform modules
infra/examples/     composed root module and the fault-injection template
docs/adr/           architecture decision records
docs/               concept, operations runbooks, threat model, migration, NIST mapping
```

`AGENTS.md` is the shared context for anyone, human or agent, building in the repository. It holds the principles, the reason-code table, the no-network test rule and each batch's acceptance commands. It changes through the same review as code, and its owner is named in `CODEOWNERS`.

### 12.2 Stack

Python with `uv` and `pyproject.toml` (hatchling), FastAPI for ingress [D3], ruff, pytest and Hypothesis for property tests. Tests make no network calls, and adapters are tested against fakes. Terraform 1.x with a committed lockfile.

### 12.3 Requirements are traceable to tests

Every binding statement in sections 2 through 10 has an ID in Appendix F. Test names reference the IDs they cover, and a CI gate fails if any ID has no test.

### 12.4 CI gates

Lint and tests. Policy lint and expectation tests on every example. Golden decision fixtures. Property tests. Replay of a recorded fixture set. An import contract that forbids the engine and meter from importing network, clock, randomness, AWS or web libraries. Terraform `fmt`, `validate`, `tflint` and `checkov`. A check that fails when an egress-firewall exception lacks an approval. Secret scanning with gitleaks, static analysis with CodeQL, dependency audit with pip-audit, Actions pinned to commit SHAs, SBOM generation, and signed images with SLSA provenance. An encoding check and a check that no example contains a real organization or internal name.

### 12.5 Standard files, content rules and support

Full Apache-2.0 license text with the copyright in `NOTICE`, `SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, `.github/CODEOWNERS`, and a `.gitignore` covering `.env` files and Python caches. Everything is generic: tenants, data classes, prices and policies in examples are synthetic and labeled illustrative, and prices carry a source and date. The local demo uses the fake adapter. Live demo calls use an OpenAI-compatible provider through a proxy that holds the key, so no key is ever in the repository or a client [D4].

The maintainer supports the latest minor release, responds to security reports under `SECURITY.md`, and deprecates a `schema_version` with at least one minor release of overlap and a migration note.

## 13. Six batches, and batch 2 proves or kills the central claim

Each batch ends with CI green on main and its acceptance shown by command output. Each batch gets an independent review against this document by a reviewer who did not build it, and the findings stay in the pull request. Batches run in the order 1, 2, 3, 4, 6, then 5 once the R1 adoption gate reads.

| Batch | Scope | Acceptance |
|---|---|---|
| 1 | Scaffold, schemas, examples, `AGENTS.md`, ADR 0001 recording this framework and one ADR per entry in Appendix C. Golden fixtures written from section 4 before any engine code | Schemas validate every example. Fixtures reviewed on their own. Outside-practitioner walkthrough held |
| 2 | Engine, lint, lint diff, explain, test | Golden fixtures pass for every reason code and strategy, and for session pins honored, broken, under each strategy, expired, combined with a conflicting `model` hint, and set on a prompt-router target. Property tests hold P2, P3 and P8, and assert that any diff enlarging the eligible set for some tenant and data class, or raising a budget, classifies as widening. Each lint failure and each widening trigger in section 8.2 has a fixture proving it fires. Import contract passes |
| 3 | Meter, reservations, two-phase evidence, replay, simulate including `--block-provider`, cost export. Release R1 | Replay of 1,000 generated decisions matches exactly. Dispatch is blocked when the decision append fails. A tampered or truncated chain is detected. Concurrent requests with fallback cannot exceed a budget. `--block-provider` fixtures report the expected unservable requests and cost change |
| 4 | Adapters, Chat Completions ingress, streaming, retries, breakers, affinity | Contract tests per adapter. Fault-injection suite (timeout, throttle storm, mid-stream drop, state store, S3 and EFS down, task kill with buffered records, lease contention with a live original writer, crash after dispatch, control-plane table unreachable) produces the expected codes and records |
| 6 | Compose demo, docs, runbooks, migration guide, load test. Release R2 | Clean clone reaches a routed request and record within the quickstart target. Sample app migrates by configuration only. p99 router-added latency under 25 ms at the default load-test rate of 200 requests per second, carried by the tasks of one zone [D7] |
| 5 | Terraform modules, example root, control-plane table, egress allowlist, deny policy, reconciliation, fault-injection template. Release R3 | Terraform checks pass. Generated IAM equals the derived ARN set. Applied once to a sandbox account, measured and published with a dated cost [D11]. The batch 6 load test, run against the sandbox at the default rate, holds p99 router-added latency under 25 ms including the synced EFS append. The zone-loss experiment restores availability and p99 within 15 minutes with no chain gap. Then destroyed |

### 13.1 Each release has a gate

R1, after batch 3, is the policy library and CLI (lint, test, explain, replay, simulate) for policy authors and reviewers. Its gate is the batch 1 walkthrough passed and a lint-clean policy over an outside catalog within one day [D15]. R2, after batches 4 and 6, is the local gateway with compose for application engineers. Its gate is a first routed request within 15 minutes [D12] and the supplied-versus-defaulted header rate read from observe-mode records. R3, after batch 5, is the AWS reference deployment for platform teams. Its gate is the adoption signal [D16].

### 13.2 Stop and pivot criteria

The build stops at batch 2 if the engine cannot be made pure with exact replay. If the batch 1 walkthrough fails, batch 2 does not start until the schema is revised. If R1 draws no adoption signal within 90 days, scope holds at the library and R2's local gateway, and batch 5 is not built [D16].

## 14. Decisions and defaults the requirements rest on

Each decision below was confirmed when this version was accepted. Defaults are variables adopters can change. Revisiting a decision requires an ADR.

| ID | Decision | Basis | Revisit when |
|---|---|---|---|
| D1 | Repository name `model-router` | Plain, searchable | Not expected |
| D2 | ECS Fargate is the reference runtime, Lambda deferred | Streaming and long generations | A serverless runtime supports long streaming without request-time limits |
| D3 | Python and FastAPI | Common, well-supported stack | Profiling shows the language is the latency constraint |
| D4 | Bedrock and OpenAI-compatible adapters ship in v1 | Covers AWS-native and multi-provider adopters | Adopters ask for another provider |
| D5 | v1 excludes semantic caching, PII redaction, learned routing as a decider, prompt rewriting, multi-Region active-active and the Responses ingress | Keeps v1 to the control point | After R2 |
| D6 | Price staleness threshold 30 days (default) | Provider pricing changes often, and the refresh job removes the toil | Adopter preference |
| D7 | SLO targets in section 6.1 and a default load-test rate of 200 requests per second | Typical for an in-path platform service | The batch 5 sandbox measurement |
| D8 | State store failure fails closed by default | P4 and P5 | Not expected |
| D9 | Prompt and completion content excluded from evidence by default | Data minimization | Not expected |
| D10 | Evidence retention default 365 days | Placeholder, with no claim that it meets any retention rule | Adopter requirement |
| D11 | Cost figures are list-price estimates until the stack is applied once to a sandbox in batch 5, measured, published with a date and destroyed | No deployment yet | Batch 5 |
| D12 | Quickstart target 15 minutes | Demonstrates executability | Batch 6 measurement |
| D13 | Batches 1 to 4 and 6 within eight weeks of acceptance, batch 5 after the R1 adoption gate | R3 is the costliest increment with the least evidence behind it | The R1 gate reads |
| D14 | RTO 15 minutes for a lost zone, zero loss for written evidence | Static stability and durable pre-dispatch writes | The batch 5 zone-loss experiment |
| D15 | Lint-clean policy over an adopter's own catalog within one day | Walkthrough target | The batch 1 walkthrough |
| D16 | Adoption signal: at least three outside issues or pull requests within 90 days of R1, otherwise hold scope and skip batch 5 | Viability signal | The R1 gate reads |
| D17 | Evaluation staleness threshold 180 days (default) | Models and workloads drift | Adopter preference |
| D18 | Rework rate target under 10 percent of commits per batch | Starting point until a baseline exists | After batch 3 |

## Appendix A. Schema fields

### Catalog entry

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Router-local identifier, stable across provider renames |
| `provider` | enum | `bedrock`, `openai_compatible`, `fake`, extensible |
| `provider_model_id` | string | Model ID, inference profile ARN or prompt router ARN |
| `kind` | enum | `model`, `inference_profile`, `prompt_router` |
| `members` | list | Prompt routers only: member model IDs |
| `regions` | list | Every Region where the request may be served, including all destination Regions |
| `residency` | list | Residency zones satisfied |
| `context_window`, `max_output_tokens` | int | Limits, worst case across members where applicable |
| `capabilities` | list | `streaming`, `tools`, `json_mode`, `vision`, `reasoning` |
| `data_classes_allowed` | list | Classes this model may receive |
| `family` | string, optional | Tokenizer family, used by simulation to decide when token counts carry over |
| `quality_tier` | int 1 to 5 or `unevaluated` | Adopter-declared |
| `quality_evidence`, `evaluated_on` | string, date | Evaluation reference and date |
| `latency_tier` | int 1 to 5 | Adopter-declared from measured p95 |
| `price` | object | `input_per_mtok`, `output_per_mtok`, `cache_read_per_mtok`, `cache_write_per_mtok`, `long_context_bands`, `service_tier`, `batch_rate`, `currency`, `effective_date`, `source` |
| `status`, `retire_after` | enum, date | `active`, `deprecated`, `blocked` |
| `owner`, `risk_tier`, `approval_ref`, `assessment_ref` | string | Governance fields, all required |

### Policy

| Element | Fields |
|---|---|
| `defaults` | `data_classes` (ordered, least to most sensitive), `default_data_class`, `max_output_tokens`, `max_request_bytes`, `price_staleness_days`, `evaluation_staleness_days`, retry and breaker defaults, session idle time, control-plane cache limit, `egress_firewall` (`on` or `exception` with an approval reference) |
| `attributes` | name, allowed values, `source` (`caller` or `attested`), and for attested attributes the attester credentials allowed to set them |
| `tenants` | `id`, `entitlements` (task types, max data class, residency), `budgets` (period, limit, warn_at, on_exhaust, downgrade_rule, overage_limit), `rate_limits`, `retry_budget`, `mode` with `review_by` when observe, `fail_mode`, `content_capture` |
| `rules` | `id`, `match`, `candidates`, `strategy`, `constraints` (`max_cost_per_request`, `min_quality_tier`, `capabilities_required`; `max_latency_tier` is reserved), `affinity` (`none` or `sticky_until_ineligible`), `fallback` (`max_attempts`, `retry_on`, `per_attempt_timeout_ms`, `total_deadline_ms`, `ttft_timeout_ms`) |

## Appendix B. Reason codes and the error contract

Hard filters apply in this order. Eliminated models are listed in candidate order, each with the first code it fails.

| Code | Removed because |
|---|---|
| `E_STATUS` | Blocked in the catalog or by the kill switch, or past `retire_after` (compared on the UTC date) |
| `E_DATA_CLASS` | Request class is not in `data_classes_allowed` |
| `E_RESIDENCY` | A residency zone of the model falls outside the tenant's residency |
| `E_CAPABILITY` | A capability in the rule's `capabilities_required` is missing |
| `E_CONTEXT` | Estimated tokens exceed `context_window` |
| `E_COST_CEILING` | Worst-case cost exceeds `max_cost_per_request` |
| `E_QUALITY_FLOOR` | Below `min_quality_tier` |
| `E_CIRCUIT_OPEN` | Breaker open in the state snapshot |
| `E_BUDGET` | Worst-case cost exceeds the snapshot balance at step 6, or the step 9 reservation fails |

| Outcome | HTTP status | Retryable | `Retry-After` |
|---|---|---|---|
| No eligible model | 422 | No | No |
| Budget exhausted | 402 | No | No |
| Rate limited | 429 | Yes | Yes |
| Entitlement violation or unknown tenant (`E_ENTITLEMENT`), undeclared attribute (`E_UNDECLARED_ATTRIBUTE`), or an unknown header, data class or attribute value (`E_BAD_HEADER`) | 400 | No | No |
| All eligible providers unavailable | 503 | Yes | Yes |
| Evidence buffer full or decision write failed | 503 | Yes | Yes |
| Router deadline exceeded | 504 | Yes | No |
| Missing, unknown or expired key (`E_UNAUTHENTICATED`) | 401 | No | No |
| Malformed or unsupported body, or a body over `max_request_bytes` (`E_BAD_REQUEST`) | 400 | No | No |
| State store unavailable and the tenant fails closed (`E_STATE_UNAVAILABLE`) | 503 | Yes | Yes |
| Provider rejected the request (`E_PROVIDER_REJECTED`) | 502 | No | No |
| Provider reported a model outside the catalog (`E_MODEL_MISMATCH`) | 502 | No | No |
| Stream failed after its first token (`E_STREAM_INTERRUPTED`), sent as the stream's last event | 502 | No | No |
| Control-plane entries past their age limit (`E_CONTROL_PLANE_UNAVAILABLE`) | 503 | Yes | Yes |

Every refusal body and every success carries `decision_id`, also returned as `X-Route-Decision-Id`. A refusal made before any decision exists (401, a malformed body, a lost state store, a stale control plane) carries `decision_id: null`, because there is no decision to record. Refusal bodies also carry the matched rule, each elimination within the tenant's entitlement with its code, and each attribute with its provenance (`supplied`, `defaulted` or `capped`), so an engineer who omitted a header sees that it was defaulted.

## Appendix C. Decision index

Each entry becomes an ADR in batch 1.

| Decision | Chosen | Alternatives considered | Gain | Cost of this choice |
|---|---|---|---|---|
| Decision method | Deterministic policy | Learned router, cascade | Replayable proof. Learned methods allowed as targets or signals | Policies must be written and maintained by people. No automatic quality optimization |
| Deployment form | Central service, plus embeddable library | Sidecar per application, library only | One enforcement point and one evidence chain | The service sits in the critical path of every model call and needs on-call |
| Build or extend | Build a reference, embeddable | Extend an existing open-source gateway | Specification owned here, engine can sit behind an existing gateway | A new codebase to maintain, and features existing gateways already have are rebuilt |
| Attribute transport | Headers | Request body extensions | Bodies stay provider-neutral and SDK-compatible | Callers must configure default headers for differentiated routing |
| Ingress | Adapter layer, Chat Completions in v1 | Single protocol | New protocols add without touching the engine | Translation gaps between protocols must be documented and tested |
| Runtime | ECS Fargate | Lambda, EKS | Streaming and long requests without cluster operations | Always-on fixed cost at low volume |
| State store | DynamoDB on demand, with a separate read-only control-plane table | ElastiCache, RDS | Conditional writes for reservations, no servers to run | A hard regional dependency, and fail-closed on its loss |
| Evidence store | Synced EFS append, batched to S3 with Object Lock | DynamoDB streams, a managed ledger database | Immutable retention, low cost, durable commit before dispatch | EFS latency inside the 25 ms budget, and compliance-mode locks prevent early deletion |

## Appendix D. Threat model detail

`docs/threat-model.md` expands each row of section 7.1 with the attack path, the control, the test that proves the control and the residual risk. The residual risks stated now are five. A caller with a legitimate high entitlement can still route correctly classified restricted data, by design. Tool calls and model output are passed through and remain the caller's responsibility. The router's availability is bounded by its Region's DynamoDB, S3 and EFS. Records written in the last minute before a manifest, and records still in the EFS buffer, could be altered by a compromised task before anchoring, which the sequence numbers and the next manifest would expose but not prevent. Rogue agent behavior is detected only through the refusal and spend anomalies the router can see.

## Appendix E. Cost line items

Estimates from AWS list prices for a US Region as understood in December 2026, to be verified in batch 5 [D11]. Fargate: two tasks of 1 vCPU and 2 GB, about $72. Internal ALB with light load, about $22. Six interface endpoints across two zones, about $88. EFS, KMS, CloudWatch metrics and alarms, about $20 to $55. S3 and DynamoDB gateway endpoints carry no hourly charge. With third-party providers: Network Firewall about $290 per zone, whose pricing covers the chained NAT gateway's hourly and processing charges, plus about $0.065 per GB processed. A NAT gateway alone costs about $35 a month when the firewall is off by declared exception. Per million requests: three standard DynamoDB writes of 1 KB or less and two reads, about $2.10. Evidence written in batches of about 500 records, under $0.05 in requests. Log ingestion at about 1 KB per request, about $0.50. Storage about 4 GB per million requests, accumulating over the retention period.

## Appendix F. Requirements register

The register lists each binding requirement with its ID, its section and the test that covers it. It is generated from tagged statements in this document during batch 1, and CI keeps it complete. Initial entries cover P1 to P9, the algorithm steps in 4.1, each reason code, each lint rule, each failure mode in 6.3, each threat control in 7.1, each review tier in 8.2 and each error-contract row in Appendix B, plus the session-affinity rules in 4.4 and the release gates in 13.1.

## Sources

- Amazon Bedrock User Guide, intelligent prompt routing, and the general availability announcement, April 22, 2025 (Established, Tier 3 vendor documentation)
- Amazon Bedrock User Guide, geographic and global cross-Region inference, and AWS Machine Learning Blog, "Securing Amazon Bedrock cross-Region inference", January 2026 (Established)
- RouteLLM, LMSYS and UC Berkeley Sky Computing Lab, 2024. RouterBench, arXiv 2403.12031, 2024. LLMRouterBench, arXiv 2601.07206, 2026 (Tier 1 research)
- OWASP Top 10 for LLM Applications 2025, and OWASP Top 10 for Agentic Applications for 2026, December 9, 2025 (Established, Tier 1)
- OpenTelemetry GenAI semantic conventions, Development status as of 2026 (Signal)
- FinOps Foundation, "Token Economics: The Atomic Unit of AI Value", May 2026, and "Introducing FOCUS 1.5", ratified December 3, 2026 (Established)
- Google SRE Workbook, "Implementing SLOs" and "Alerting on SLOs", 2018 (Established)
- SR 26-2 and OCC Bulletin 2026-13, April 17, 2026. NIST AI RMF 1.0 and NIST AI 600-1. NIST SP 2400-101 initial public draft, December 9, 2026 (Established, draft noted as Signal)
- SLSA v1.0 and NIST SP 800-218 (Established)
