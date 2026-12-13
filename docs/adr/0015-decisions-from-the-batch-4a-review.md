# ADR 0015: Decisions from the independent review of batch 4a

- Status: Accepted with framework v1.4
- Date: 2026-12-13
- Framework: v1.4

## Context

A reviewer who did not build batch 4a reproduced one critical finding, ten major and four minor. A script reproduced each finding before it was reported. Fixing them settled thirteen points that ADR 0014 left open or got wrong. The item numbers below are the ones code comments cite.

## Decision

1. **The provider gets the decided `max_tokens`.** Before this, adapters sent the caller's value, so a request capped at 4,096 tokens could ask for 100,000 and spend past its hold. A request that omitted the value got the provider's default. The canonical request handed to an adapter now always carries the capped or defaulted value from the decision.
2. **Adapter defects still settle.** An adapter that raises anything other than a ProviderError is treated as a server error. The attempt is recorded and the hold settles, and the caller gets the Appendix B envelope rather than a bare 500. Translation and parse failures in the adapters are now client or server errors. They cover invalid base64 image data, a tool with no name, and a stream chunk that is not an object.
3. **Breakers have one probe holder.** While a breaker is open or half-open, only the request holding the probe may report. A slow call that started before the breaker opened can no longer close it. A request claims probes only for the models it will try, so another rule's traffic cannot hold them. If the probe is taken, the model is treated as open and the request is decided again, so the snapshot in the record is the one the decision used. Every probe goes back when its request settles. A stream that is never read dispatches nothing. Closing or dropping it releases the hold and the probe and records an outcome with no attempts.
4. **Reported models match exactly.** A report matches when it is the catalog id or the id followed by a date (`-2026-01-01` or `-20260101`). A longer name that merely starts with the id is a different model. A prompt router's report must be a member id or a Bedrock foundation-model or inference-profile ARN that ends with one.
5. **Missing usage is charged at worst case.** When a provider reports no usage, the attempt is charged as estimated input plus worst-case output, and the outcome record carries `usage_reported: false`. A provider that ignores `include_usage` can no longer make a call free.
6. **Fail-open needs a kill-switch read.** A task that has never read the kill switch fails closed even for a fail-open tenant. Section 6.3 says fail-open never applies to revocations. Batch 4b adds the age limit on that read.
7. **Bedrock error codes are compared case-insensitively.** botocore names in-stream errors in lowerCamel case, for example `throttlingException`. They were misread as client errors, which skipped fallback and the breaker.
8. **Observe-mode rate limits replay.** Observe mode dispatches through any refusal but a 400, so replay accepts a recorded 429 in place of such a refusal.
9. **The retry budget pays only for retries.** The budget is charged after the backoff and deadline checks, so a request that ends in 504 without retrying spends nothing.
10. **The body limit holds without Content-Length.** The ingress reads the body incrementally and refuses it once it passes `max_request_bytes`, so a chunked upload cannot make the router buffer it all.
11. **Duplicate routing headers are refused at ingress.** A routing header that appears twice is refused with 400 `E_BAD_HEADER` before the headers are merged. Otherwise a caller could override a value an upstream gateway set.
12. **Provider calls are bounded in real time by default.** `create_app` gives the router a thread pool when none is configured, so every attempt is abandoned at its timeout whatever the adapter's transport does. `bedrock_client()` builds a Bedrock client with bounded timeouts and no SDK retries, because the router retries inside the request deadline.
13. **No decision id without a record.** An observe-mode request refused for having nowhere to go is not recorded, so it returns `decision_id: null`, as Appendix B requires.

## Review

The reviewer confirmed the following:

- a durable decision record precedes every dispatch in each path;
- fallback stays inside the attempt order;
- backoff and `Retry-After` respect the deadline;
- settlement is idempotent;
- the server-sent events are what a stock OpenAI SDK accepts;
- keys are hashed, expiring and scoped by kind;
- the caller's credentials are never forwarded;
- the core imports no SDK.

`tests/test_review4a_regressions.py` reproduces each finding with the reviewer's input. The tests that passed for the wrong reason now check the cases they missed. Those were lowerCamel Bedrock errors, negative model-name matches, chunked bodies, and probe ownership through the pipeline rather than the unit alone.
