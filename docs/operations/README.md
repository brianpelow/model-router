# Operations

The adopter's platform team owns the router, its SLOs and these runbooks (framework 6.5). There is one runbook per failure mode in section 6.3, plus one each for the error budget, chain gaps, lost telemetry and the section 7.2 detections. Every alarm links here through [alarms.yaml](alarms.yaml), which tests keep complete.

The router's first move in every failure is already decided by the framework: refuse, or fall back inside the eligible set, and record it. A runbook never asks an operator to relax a constraint to restore service. Any change that would widen what the router does goes through a reviewed policy change with a simulate report (section 8.2).

## Failure modes

| Failure mode (section 6.3) | Runbook |
|---|---|
| One provider times out or throttles | [One provider times out or throttles](provider-degraded.md) |
| Every eligible model unavailable | [Every eligible model unavailable](all-providers-unavailable.md) |
| Mid-stream provider failure | [Mid-stream provider failure](stream-interrupted.md) |
| State store unavailable | [State store unavailable](state-store-unavailable.md) |
| S3 evidence bucket unavailable | [S3 evidence bucket unavailable](evidence-bucket-unavailable.md) |
| EFS unavailable | [EFS unavailable](evidence-buffer-unavailable.md) |
| Control-plane table unreachable | [Control-plane table unreachable](control-plane-unreachable.md) |
| Task killed with buffered records | [Task killed with buffered records](task-killed-with-buffered-records.md) |
| Task crashes after dispatch | [Task crashes after dispatch](crash-after-dispatch.md) |
| Invalid config pushed | [Invalid config pushed](invalid-config.md) |
| Prices stale | [Prices stale](prices-stale.md) |
| Provider reports a model outside the catalog | [Provider reports a model outside the catalog](unknown-provider-model.md) |

## Alarms

`wired` says where each alarm fires today. The local gateway raises the `code` alarms through its alarm hook, which prints them. CloudWatch alarms, the control-plane table and the detections are built with the AWS reference in batch 5.

| Alarm | Source | Section | Wired | Runbook |
|---|---|---|---|---|
| `config_rejected` | code | 6.3 | local | [Invalid config pushed](invalid-config.md) |
| `control_plane_refresh_failed` | code | 6.3 | batch 5 | [Control-plane table unreachable](control-plane-unreachable.md) |
| `unknown_provider_model` | code | 6.3 | local | [Provider reports a model outside the catalog](unknown-provider-model.md) |
| `reconciler_failed` | code | 4.2 | local | [Task crashes after dispatch](crash-after-dispatch.md) |
| `late_settle_unmatched` | code | 4.2 | local | [Task crashes after dispatch](crash-after-dispatch.md) |
| `evidence_tail_repaired` | code | 3.4 | local | [EFS unavailable](evidence-buffer-unavailable.md) |
| `telemetry_lost` | code | 6.5 | local | [Telemetry lost](telemetry-lost.md) |
| `burn_rate` | required | 6.2 | batch 5 | [Router availability error budget burning](slo-burn.md) |
| `fallback_rate` | required | 6.5 | batch 5 | [One provider times out or throttles](provider-degraded.md) |
| `breaker_opens` | required | 6.5 | batch 5 | [One provider times out or throttles](provider-degraded.md) |
| `evidence_buffer_depth` | required | 6.5 | batch 5 | [S3 evidence bucket unavailable](evidence-bucket-unavailable.md) |
| `oldest_buffered_record_age` | required | 6.5 | batch 5 | [S3 evidence bucket unavailable](evidence-bucket-unavailable.md) |
| `control_plane_refresh_age` | required | 6.5 | batch 5 | [Control-plane table unreachable](control-plane-unreachable.md) |
| `state_store_latency` | required | 6.5 | batch 5 | [State store unavailable](state-store-unavailable.md) |
| `chain_gap` | required | 6.5 | batch 5 | [Chain gap or duplicate sequence](chain-gap.md) |
| `price_stale_count` | required | 6.5 | batch 5 | [Prices stale](prices-stale.md) |
| `auth_failure_spike` | detection | 7.2 | batch 5 | [Security and spend detections](security-detections.md) |
| `unexplained_control_plane_write` | detection | 7.2 | batch 5 | [Security and spend detections](security-detections.md) |
| `data_class_or_residency_spike` | detection | 7.2 | batch 5 | [Security and spend detections](security-detections.md) |
| `observe_would_refuse` | detection | 7.2 | batch 5 | [Security and spend detections](security-detections.md) |
| `config_hash_change_outside_deploy` | detection | 7.2 | batch 5 | [Invalid config pushed](invalid-config.md) |
| `budget_burn_anomaly` | detection | 7.2 | batch 5 | [Security and spend detections](security-detections.md) |

## Telemetry

Set `MR_TELEMETRY=otlp:<collector url>` or `OTEL_EXPORTER_OTLP_ENDPOINT` to send traces and metrics over OTLP/HTTP, or `MR_TELEMETRY=file:<dir>` to write them as JSON lines. Each request is a `model_router.route` span with one `chat {model}` span per provider attempt, in the OpenTelemetry GenAI conventions. Router-added latency, the section 6.1 objective, is the `model_router.added_latency` histogram and the `model_router.added_latency_ms` span attribute. Telemetry is dropped, never waited for, when its queue is full, and `telemetry_lost` says so.
