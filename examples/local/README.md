# Local gateway configuration

Illustrative. These files run the gateway with no account and no provider key: every model in `catalog.yaml` uses the scripted fake provider.

| File | What it is |
|---|---|
| `catalog.yaml` | Three fake models with synthetic prices, quality tiers and governance fields |
| `policy.yaml` | Tenant `t-demo` enforces. Tenant `t-observe` runs in observe mode until its `review_by` date. Rules for `summarize` on internal data, `code` with session affinity, and a catch-all |
| `faults.yaml` | A fault script. Set `MR_FAKE_SCRIPT` to it and the first `code` request is throttled on `balanced-medium` and falls back to `careful-large` |

The gateway reads them by default. Point `MR_POLICY` and `MR_CATALOG` at your own files to try your policy, and check them first with `router lint`. To call a real provider, add a catalog entry with `provider: openai_compatible` and set `MR_OPENAI_BASE_URL` and the variable named by `MR_OPENAI_API_KEY_ENV`, or `provider: bedrock` with the `bedrock` extra and `MR_AWS_REGION`. Every setting is listed in `src/model_router/local.py`.

## Scripted faults

Each fake model maps to a list of steps, and the last step repeats. A step can set `error` (`timeout`, `throttled`, `server_error` or `client_error`), `retry_after`, `delay_s`, `text`, `output_tokens`, `drop_after` to cut a stream after that many chunks, and `reported_model` to make the provider report a model outside the catalog. Use them to test your own fallback and error handling before you touch a real provider (framework section 10.4).

The gateway runs as one process. Its state store is in memory, so budgets and rate limits reset when it restarts, and the evidence file continues its chain under a new epoch. The AWS reference in batch 5 replaces both with DynamoDB and EFS.
