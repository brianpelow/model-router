# S3 evidence bucket unavailable

## Signal

Alarms: evidence_buffer_depth, oldest_buffered_record_age. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

Requests keep flowing. Decision and outcome records are durable once they are appended and synced to the task's buffer on EFS, which is sized for 30 minutes of peak traffic (6.3). The flusher retries and copies batches to the Object Lock bucket when it returns. If the buffer fills, requests are refused with 503 `E_EVIDENCE_UNAVAILABLE` (P5).

## Triage

1. Watch buffer depth against capacity and the age of the oldest unflushed record. The time to a full buffer is capacity minus depth, divided by the write rate.
2. Check whether manifests are still being published. A manifest gap means truncation would be harder to prove for that window.

## Mitigate

- Restore access to the bucket (permissions, endpoint, KMS key).
- If the buffer will fill before access returns, plan for refusals. Do not resize the buffer under load without testing the append latency.

## Never

Never disable the decision-record write to keep serving. No evidence, no call (P5).

## Recovered when

Buffer depth drains to near zero, the oldest record age falls, and the next manifest covers the backlog.
