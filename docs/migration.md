# Migrating an application to the router

An application that already uses an OpenAI-compatible SDK moves behind the router by configuration: a new base URL, a router key, and default headers when it needs more than the catch-all rule (framework section 10.1). The request body does not change. [`examples/sample-app`](../examples/sample-app) shows the whole migration as the difference between two configuration files, and `tests/test_migration.py` runs it.

## The change

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",  # the router, not the provider
    api_key=os.environ["ROUTER_API_KEY"],  # a router key, from `router keys issue`
    default_headers={
        "X-Route-Task": "summarize",  # which rule applies
        "X-Route-Data-Class": "internal",  # what the data is
    },
    max_retries=1,  # 0 or 1, see below
)
```

With no headers, a request gets the catch-all rule and the tenant's most restrictive data class. That is correct and safe, and it may offer fewer models than the request could use. Set the task and data-class headers to get differentiated routing.

Start in observe mode. A tenant declared `mode: observe` with a `review_by` date gets full decisions and records, while each request goes to the catalog model it names in `model` (section 5.7). `router records --tenant <id> --mode observe --summary` shows what enforcement would have done and how often your headers were supplied or defaulted. Move to `enforce` with a reviewed policy change once the records look right.

## Set `max_retries` to 0 or 1

The router already retries and falls back to the next eligible model inside the request deadline (section 6.4). Stock OpenAI SDKs also retry 503 and 504 twice by default, and every client retry is a new request with its own decision, reservation and record. With the defaults, one logical request can become three billed attempts at the router, each of which may itself fall back. Set `max_retries` to 0, or to 1 if you want one retry after the router's own deadline (section 10.3).

## What changes in responses

| What | Before | Behind the router |
|---|---|---|
| `model` in the response body | The provider's model name | The catalog id that served the request |
| Which model served it | The `model` you sent | `X-Route-Model` header, always authoritative |
| `model` in the request body | Chooses the model | A hint. Used first by the `ordered` strategy when eligible, reported when eliminated or unknown, never a way out of the matched rule (section 3.3) |
| Decision id | None | `X-Route-Decision-Id` header and `decision_id` in the body, on success and refusal |
| Errors | Provider errors | The standard error envelope (`error.type`, `error.code`, `error.message`) with the router's reason code, the matched rule, entitled eliminations and attribute provenance |
| Trace context | Yours, if you send it | Joined: send `traceparent` and the router's spans and the provider call sit under your span |

Status codes a stock SDK will see from the router (Appendix B):

| Status | Code | Retry? | What to do |
|---|---|---|---|
| 400 | `E_ENTITLEMENT`, `E_UNDECLARED_ATTRIBUTE`, `E_BAD_HEADER`, `E_BAD_REQUEST` | No | Fix the header or body. The body says which attribute and why |
| 401 | `E_UNAUTHENTICATED` | No | Check the key and its expiry |
| 402 | `E_BUDGET` | No | The tenant's budget is spent. Talk to its owner |
| 422 | `E_NO_ELIGIBLE` | No | No model the policy allows can serve this request. Read the eliminations |
| 429 | `E_RATE_LIMITED` | Yes, after `Retry-After` | Slow down |
| 502 | `E_PROVIDER_REJECTED`, `E_MODEL_MISMATCH`, `E_STREAM_INTERRUPTED` | No | The provider refused the request, reported an unapproved model, or cut a stream |
| 503 | `E_ALL_UNAVAILABLE`, `E_EVIDENCE_UNAVAILABLE`, `E_STATE_UNAVAILABLE`, `E_CONTROL_PLANE_UNAVAILABLE` | Yes, after `Retry-After` | The router refused rather than relax a control |
| 504 | `E_DEADLINE` | Yes | The deadline passed before a model answered |

The OpenAI SDK raises `APIStatusError` for these, and `exc.body["code"]` holds the reason code.

## Translation gaps between Chat Completions and Bedrock Converse

The ingress speaks Chat Completions. The OpenAI-compatible adapter passes the body through with the catalog's model id. The Bedrock adapter translates it to Converse, and these are the gaps. A request the adapter cannot translate fails with 502 `E_PROVIDER_REJECTED` rather than being sent in a changed form.

### Tools

Tool definitions become Converse `toolSpec` entries, assistant `tool_calls` become `toolUse` blocks, and `tool` messages become `toolResult` blocks in a user turn. Tool call arguments must be valid JSON. `tool_choice` is not translated, so Bedrock uses its own default choice. Consecutive turns with the same role are merged because Converse requires alternating roles.

### JSON mode

`response_format` of `json_object` or `json_schema` is not translated for Bedrock and fails with `E_PROVIDER_REJECTED`. The capability check helps: a JSON response format requires the `json_mode` capability, so a rule's candidates without it are eliminated with `E_CAPABILITY` before dispatch. List `json_mode` only on Bedrock entries you have verified, or route JSON-mode work to OpenAI-compatible models.

### Streaming

Streams need the `streaming` capability. Converse stream events become Chat Completions chunks, tool-use deltas included, and usage arrives in the final chunk when you set `stream_options.include_usage`. Nothing is retried after the first token. A cut stream ends with an error event carrying `E_STREAM_INTERRUPTED`, and the attempt is charged at its worst case. A stream with no first token inside `ttft_timeout_ms` falls back like any failed attempt.

### Other fields

- `n` must be 1.
- `seed` and `user` are passed to OpenAI-compatible providers and dropped for Bedrock.
- Images must be base64 `data:` URLs for Bedrock.
- `system` and `developer` messages both become the Converse system prompt.
- The trace context reaches OpenAI-compatible providers as a `traceparent` header. The Bedrock adapter does not forward it yet, because the AWS SDK does not take per-call headers. The decision record still carries the trace id (ADR 0018).
