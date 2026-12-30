# model-router

**Learned routers can advise. Policy decides, and every decision carries its proof.**

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Status: R1 and R2 built, gates pending](https://img.shields.io/badge/status-R1%20and%20R2%20built%2C%20gates%20pending-orange.svg)](ROADMAP.md)
[![Framework v1.6](https://img.shields.io/badge/framework-v1.6-informational.svg)](docs/framework.md)

`model-router` sits between your applications and the models they call. For every request it decides which model may serve it, which one should, and what that cost, and it writes a record anyone can replay to get the same answer.

> **Status, December 2026.** The design was accepted after an independent review ([framework](docs/framework.md), [review history](docs/design/review-history.md)). Nothing is published to a package index yet. The R1 library and CLI run from source today (below): the decision engine, `lint`, `diff`, `explain`, `test`, `verify`, `replay`, `simulate` and `export-cost`. R1 is released once outside practitioners pass its gate. The R2 local gateway is built too: it runs with Docker Compose or `uv`, with fake providers by default, and CI times a fresh clone to its first routed request and load-tests it at 200 requests per second against a provider that takes a second per call. R2 is released once its gate reads. The local gateway is for development, demos and evaluation, not production. The AWS reference deployment is batch 5. The central claim is tested first: if decisions can't be replayed exactly, the build stops for a redesign. Maintained by [brianpelow](https://github.com/brianpelow), who owns the schemas, ADR approval and releases.
>
> **What helps most now:** read the framework and open an issue on anything you wouldn't approve, or volunteer for the R1 walkthrough: write a routing policy for a case of your own from the docs alone, following [docs/walkthrough.md](docs/walkthrough.md). Watch the repo to get R1.

## Today nobody can prove where a request went or what it cost

Teams that call more than one model choose models in application code. Each team writes its own fallback, tracks spend its own way, and keeps no record of which model saw which data. When a risk reviewer asks whether restricted data ever reached an unapproved model, and whether spend stayed inside the approved limit, nobody can answer from evidence. As teams add models and cost standards start to expect spend broken out by model, that question gets harder to avoid.

Learned routers, such as RouteLLM or Amazon Bedrock Intelligent Prompt Routing, predict which model will answer best for the price. That helps with cost, and it can't answer the reviewer, because a prediction can't be replayed or traced to a rule someone approved.

## Policy decides, and the same inputs always give the same answer

The decision is a pure function of the request's declared attributes, a reviewed policy, a model catalog and a snapshot of runtime state.

```mermaid
flowchart LR
  A[Request] --> E1
  subgraph E1[Eliminate]
    B[Cap attributes at entitlements] --> C[Match first rule] --> D[Hard filters, one reason code each]
  end
  E1 --> R[Rank by strategy]
  R --> F[Reserve budget and write decision record]
  F --> S
  subgraph S[Eligible set only]
    H[Dispatch, fall back to the next ranked model]
  end
  S --> I[Settle cost and write outcome record]
```

Constraints remove models, a strategy ranks what's left, and fallback never leaves the eligible set. An outage is never a reason to send restricted data to a model that wasn't approved for it. If the router can't write its record, the request doesn't go out, and a refused request comes back with a reason code for every model that was ruled out.

## Try the engine from source

```bash
git clone https://github.com/brianpelow/model-router && cd model-router
uv sync
uv run router explain --policy tests/golden/policy.yaml --catalog tests/golden/catalog.yaml \
  --tenant t-app --task summarize --data-class internal \
  --input-tokens 1000 --max-tokens 1000 --budget 50
uv run router test --policy tests/golden/policy.yaml --catalog tests/golden/catalog.yaml \
  tests/golden/fixtures.yaml
```

`explain` prints the matched rule, every eliminated model with its reason code, the ranking and the budget hold. `test` runs the 37 golden decisions, written before the engine existed, and the engine reproduces all of them.

The evidence commands work on a chain of records. `examples/records/chain.jsonl` was written by the reference pipeline:

```bash
uv run router verify examples/records/chain.jsonl
uv run router replay --policy examples/basic/policy.yaml --catalog examples/basic/catalog.yaml \
  examples/records/chain.jsonl
uv run router simulate --policy examples/basic/policy.yaml --catalog examples/basic/catalog.yaml \
  examples/records/chain.jsonl --block-provider bedrock
uv run router export-cost --catalog examples/basic/catalog.yaml examples/records/chain.jsonl
```

`verify` checks the hash chain and lists any request with no outcome record. `replay` decides each request again from the record and the configuration it names and confirms the result is identical. `simulate` decides the same requests under a different configuration and reports what changes, what could no longer be served and a cost range, never a single savings figure. `export-cost` writes daily rows aligned to FOCUS 1.5.

## Run the gateway

With Docker:

```bash
git clone https://github.com/brianpelow/model-router && cd model-router
docker compose run --rm router router keys issue t-demo   # prints a key once; copy it
docker compose up -d
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <the key>" -H "Content-Type: application/json" \
  -H "X-Route-Task: summarize" -H "X-Route-Data-Class: internal" \
  -d '{"model": "fast-small", "messages": [{"role": "user", "content": "Hello"}]}'
docker compose exec router router records .router/evidence.jsonl --tenant t-demo
```

Or with `uv`: `uv run --extra server router keys issue t-demo`, then `uv run --extra server router serve`. The response carries `X-Route-Decision-Id` and `X-Route-Model`, and the record is in `.router/evidence.jsonl`, ready for `verify` and `replay`. Every model in [examples/local](examples/local) is a scripted fake, so no account or provider key is needed. That page shows how to point it at a real provider and how to script faults. `scripts/quickstart.sh` runs these steps and times them, and CI runs it on a fresh clone against the 15-minute target.

More: [how the router works](docs/concept.md), [migrating an application](docs/migration.md), [operations runbooks](docs/operations/README.md), [threat model](docs/threat-model.md).

## The interface: one base URL, two headers, one replayable record

Applications keep their OpenAI-compatible SDK and change two settings:

```python
from openai import OpenAI

client = OpenAI(
    base_url="https://router.internal/v1",
    api_key=ROUTER_KEY,
    default_headers={"X-Route-Task": "summarize", "X-Route-Data-Class": "internal"},
    max_retries=1,  # the router already retries and falls back inside its deadline
)
```

With no headers, a request gets the catch-all rule and the tenant's most restrictive data class. It works, and it may see fewer models.

Each request produces a decision record before dispatch and an outcome record after it, linked by `decision_id`:

```json
{"decision_id": "6f1c...", "rule_id": "summarize-internal",
 "eliminated": [{"model": "general-large", "code": "E_COST_CEILING"}],
 "ranked": ["general-small"],
 "policy_sha256": "9a4e...", "catalog_sha256": "c07b..."}

{"decision_id": "6f1c...", "served_by": "general-small",
 "cost": {"actual": 0.00041, "currency": "USD"}}
```

`router replay <decision_id>` reruns the decision from its record and confirms it matches. Refusals use the standard error envelope: 422 when no model is eligible, 402 when the budget is spent, each with the reason codes and whether each attribute was supplied, defaulted or capped.

What the platform team writes behind it: a catalog entry that describes a model and what it may receive, and a rule that decides which models serve which work. The catalog entry shows every field lint requires. The example is trimmed: `general-large` is defined the same way, and tenants and budgets are left out.

```yaml
# catalog.yaml (illustrative)
schema_version: "1.0"
models:
  - id: general-small
    kind: model
    provider: bedrock
    provider_model_id: example.small-model-v1
    regions: [us-east-1]
    residency: [us]
    context_window: 128000
    max_output_tokens: 4096
    capabilities: [streaming, tools]
    data_classes_allowed: [public, internal]
    quality_tier: unevaluated
    latency_tier: 2
    price: { input_per_mtok: 0.25, output_per_mtok: 1.25, currency: USD,
             effective_date: 2026-12-01, source: provider pricing page }
    status: active
    owner: platform-team
    risk_tier: low
    approval_ref: EXAMPLE-0001
    assessment_ref: EXAMPLE-VENDOR-01

# policy.yaml (illustrative, one rule plus the required catch-all)
rules:
  - id: summarize-internal
    match: { task_type: summarize, data_class: internal }
    candidates: [general-small, general-large]
    strategy: cheapest_eligible
    constraints: { max_cost_per_request: 0.01 }
  - id: catch-all
    match: {}
    candidates: [general-large]
    strategy: ordered
```

## Gateways route requests. This proves why each one went where it did

Open-source and managed AI gateways already proxy requests, switch providers and meter usage. `model-router` adds what they don't specify: a decision defined as a pure function, a per-request record of every eliminated model against a hashed, reviewed policy, and replay. The engine ships as a library with no network dependency, so a team already running a gateway can embed it behind that gateway rather than replacing it. Learned routers can be a target or a recorded signal, never the decider.

## Built for three readers

- **Application engineers** get fallback, cost visibility and an audit trail without writing any of it. In exchange they give up choosing models in code, and every call takes one extra hop (target under 25 ms added at p99) that fails closed rather than sending unrecorded traffic.
- **Platform teams** decide which models serve which work through policy changes they can lint, test and simulate before they ship, and export per-model cost in the FOCUS 1.5 format ratified in December 2026.
- **Risk owners and auditors**: first-line risk owners approve catalog entries, and auditors confirm from the records where restricted data went and that spend stayed within its limits.

## Documentation

| Document | What's in it |
|---|---|
| [Framework](docs/framework.md) | The full requirements: principles, schemas, the decision algorithm, the AWS reference deployment, reliability, security, governance, cost and the build plan |
| [Concept](docs/concept.md) | How the router decides, in one page |
| [Migration guide](docs/migration.md) | Moving an application behind the router, what changes in responses, and the Bedrock translation gaps |
| [Operations](docs/operations/README.md) | One runbook per failure mode, and every alarm with its runbook |
| [Threat model](docs/threat-model.md) | Each threat with its attack path, control, proving test and residual risk |
| [NIST AI RMF mapping](docs/nist-ai-rmf-mapping.md) | Each control objective mapped to the AI RMF functions |
| [ROADMAP.md](ROADMAP.md) | Where the build stands, release gates and the conditions that stop the work |
| [Review history](docs/design/review-history.md) | How the framework was reviewed before acceptance |

## Contributing and security

Critiques of the framework and volunteers for the batch 1 walkthrough are the most useful contributions right now, both through issues. Please report security issues privately through GitHub's security advisory form, not in public issues.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
