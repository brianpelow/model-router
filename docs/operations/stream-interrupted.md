# Mid-stream provider failure

## Signal

Alarms: fallback_rate (streamed attempts recorded as `stream_dropped`). See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

After the first token nothing is retried (6.3). The stream ends with an error event carrying 502 `E_STREAM_INTERRUPTED`, and the attempt is charged at its worst case because the provider may bill the whole response (6.4).

## Triage

1. Count `stream_dropped` attempts per model in outcome records.
2. Separate provider cuts from callers that went away: both end as `E_STREAM_INTERRUPTED`, and a caller disconnect shows no provider error in the router's logs.
3. Check the time-to-first-token timeout. If it is too tight, streams fail before the first token and fall back, which is a different failure.

## Mitigate

- Raise the issue with the provider if one model's streams drop.
- Tell callers that an interrupted stream must be retried by them as a new request, which gets its own decision.

## Never

Never resume or splice a stream on another model. The caller has already received part of one model's answer.

## Recovered when

`stream_dropped` attempts return to baseline for the model.
