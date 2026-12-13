# How the router works

`model-router` is a control point between applications and the models they call. For every request it decides which model may serve it, which one should, and what that cost, and it writes a record anyone can replay to get the same answer. The [framework](framework.md) is the specification. This page is the short version for someone deciding whether to use it.

## The decision is a function

The decision is `decide(attributes, policy, catalog, state)`. It reads the request's declared attributes, a reviewed policy, the model catalog and a snapshot of runtime state, and it performs no I/O (P1). Everything it read goes into the decision record, so the same inputs give the same decision on any machine, and `router replay` proves it.

It never reads the prompt (P7). Routing uses declared attributes, such as the task and data-class headers, and deterministic measurements such as a token estimate. A classifier that looks at content can run before the router and hand it an attested attribute, which is recorded like any other input.

## Eliminate, then rank

The policy's rules are ordered and the first match wins. The matched rule names candidate models and a strategy. Hard filters run first and remove candidates in a fixed order, each with a reason code: status, data class, residency, capability, context window, cost ceiling, quality floor, an open breaker, budget. Only then does the strategy rank what is left: candidate order, cheapest, fastest or highest quality within cost. A preference can never bring back a model a filter removed (P2).

If nothing survives, the request is refused with a status a stock SDK understands and a body that lists each eliminated model the tenant could ever use, with its code.

## Fallback stays inside the eligible set

When the chosen model fails in a retryable way, the router tries the next model in the ranked set, inside the request deadline and the tenant's retry budget. It never tries a model outside that set (P3). An outage is never a reason to send restricted data to a model that was not approved for it. The router refuses with 503 instead.

## No record, no call

Before anything leaves for a provider, the router reserves the worst-case cost against the tenant's budget (P4) and makes the decision record durable (P5). If either fails, nothing is sent. After the call it settles the actual cost, releases the rest of the hold and writes an outcome record linked by `decision_id`. Records are hash-chained with sequence numbers, so a missing or altered record shows.

## Callers narrow, never widen

Entitlements held in the policy set the ceiling for each tenant. A caller can ask for something more restricted, never less (P8). A missing data class defaults to the most restrictive class the tenant holds. A class above the entitlement is refused, never quietly lowered.

## Observe before enforce

A tenant in observe mode gets full decisions and records while its requests go to the model the caller named (P9). Teams adopt this way: the records show what enforcement would have done and how often the headers were supplied, and the move to enforce is a reviewed policy change.

## The pieces

| Piece | Where | I/O |
|---|---|---|
| Engine and meter | `engine.py`, `meter.py`, `model.py` | None |
| Lint, explain, test, simulate, replay | `lint.py`, `explain.py`, `simulate.py`, `replay.py`, `cli.py` | Files only |
| Pipeline | `pipeline.py`: reserve, record, dispatch, settle, record | Through injected stores and adapters |
| Ingress | `server.py`: Chat Completions, authentication, the error envelope | HTTP |
| Provider adapters | `adapters/`: OpenAI-compatible, Bedrock Converse, scripted fake | Network |
| Evidence | `evidence.py`, `sinks.py`, `durability.py` | Synced files, object storage |
| Telemetry | `telemetry.py` builds OTLP in the GenAI conventions, `telemetry_export.py` sends it | OTLP/HTTP or files |
| Local gateway | `local.py` wires all of it from `MR_*` settings | All of the above |

The engine ships as a library with only two dependencies, so a team already running a gateway can embed the decision logic and the record format behind it.

## Where to go next

- Run it: the README's quickstart, then [examples/local](../examples/local).
- Move an application: [migration.md](migration.md).
- Operate it: [operations](operations/README.md).
- Challenge it: [threat-model.md](threat-model.md) and the [framework](framework.md). Issues are welcome.
