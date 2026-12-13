# Telemetry lost

## Signal

Alarms: telemetry_lost. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

Requests are unaffected. Telemetry is encoded as each request finishes and put on a bounded queue. When the queue is full it is dropped, and when a send fails the batch is lost, and either way the request has already been answered and recorded (ADR 0018, ADR 0019). The alarm fires at most once a minute and its detail gives the running counts of dropped and failed exports. Decision and outcome records are the evidence and are never affected; traces and metrics are a view of them.

## Triage

1. Read the counts in the alarm detail. Failures with no drops mean the collector or the file target is unreachable. Drops mean the exporter cannot keep up with the request rate.
2. For an OTLP target, check the collector's health and the endpoint in `MR_TELEMETRY` or `OTEL_EXPORTER_OTLP_ENDPOINT`. For a file target, check disk space.

## Mitigate

- Restore the collector. Exports resume on the next flush, every second.
- If drops continue at steady load, send to a collector closer to the router, or run more gateway tasks.

## Never

Never make export block the request path to avoid losing telemetry. The latency objective in section 6.1 outranks a complete trace, and the records hold the truth.

## Recovered when

The alarm stops firing and new spans arrive at the collector.
