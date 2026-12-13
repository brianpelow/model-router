# Threat model

This document expands each threat in framework section 7.1 with how the attack would work, the control that answers it, the test that proves the control, and what risk remains. It answers Appendix D. No control here depends on trusting the caller.

Status uses the framework's three words. **Controlled** means the router prevents it. **Recorded** means the router detects it or leaves evidence of it. **Passed through** means it is outside the router, and callers should know that. Requirement IDs come from `requirements/register.yaml`. A test reference is `file::function` under `tests/`, and `tests/test_docs.py` checks that each one exists. Controls that belong to the AWS reference deployment are proved in batch 5 and are marked that way.

## Threats

### Caller claims a lower data class to reach a cheaper model

Status: Controlled. Requirement: THR-CLASS-SPOOF.

Attack path: a caller sends `X-Route-Data-Class: public` for confidential data, hoping cheaper models become eligible.

Control: the class is capped at the tenant's entitlement and, when absent, defaults to the most restrictive class the tenant holds (P8). A class above the entitlement is refused with 400 `E_ENTITLEMENT`, never capped downward. Hard filters run before ranking, so no strategy can rank around them (P2).

Proving tests: `test_engine_properties.py::test_p8_callers_cannot_widen_beyond_entitlement`.

Residual risk: a caller with a legitimate high entitlement can still label restricted data as a lower class it is entitled to. The router cannot read content to check the label (P7). The control is the entitlement ceiling and the record of what was supplied.

### Caller steers routing with custom attributes

Status: Controlled. Requirement: THR-ATTR-STEER.

Attack path: a caller sets an attribute such as complexity to reach a model a rule reserves for other work, or tries to set data class or residency through a custom attribute.

Control: data class and residency come only from the classification header capped by entitlements. Attributes are declared with their allowed values, undeclared ones are refused with 400 `E_UNDECLARED_ATTRIBUTE`, and `attested` attributes need an attester credential that the policy binds to them.

Proving tests: `test_engine_rules.py::test_custom_attributes_cannot_set_data_class`, `test_engine_rules.py::test_attested_attribute_from_an_attester_routes_and_others_are_refused`.

Residual risk: a `caller` attribute is the caller's claim. Rules that matter for control should match on attested attributes.

### Downgrade during an outage

Status: Controlled. Requirement: THR-OUTAGE-DOWNGRADE.

Attack path: an attacker, or an ordinary outage, makes every approved model fail, hoping the router falls back to whatever is up.

Control: fallback chooses only from the eligible, ranked set computed for the request (P3). When that set is exhausted the request is refused with 503 `E_ALL_UNAVAILABLE`.

Proving tests: `test_engine_properties.py::test_p3_fallback_attempts_stay_inside_the_ranked_set`.

Residual risk: availability. The router chooses refusal over relaxation by design.

### Unbounded consumption (LLM10:2025)

Status: Controlled. Requirement: THR-UNBOUNDED.

Attack path: a caller sends large bodies, huge `max_tokens`, request floods or retry storms to run up spend or exhaust capacity.

Control: budget holds are reserved at worst case before dispatch, `max_tokens` is capped at the policy limit and sent to the provider capped, bodies over `max_request_bytes` are refused, and rate limits and per-tenant retry budgets bound traffic.

Proving tests: `test_runtime.py::test_rate_limits_refuse_with_429_and_retry_after_and_replay`, `test_runtime.py::test_the_retry_budget_caps_retries_during_a_throttle_storm`, `test_server.py::test_bodies_over_the_size_limit_and_unsupported_fields_are_400`, `test_review4a_regressions.py::test_c1_the_provider_gets_the_decided_max_tokens`.

Residual risk: spend up to the approved budget is still spend. Budget burn anomalies are a detection (section 7.2).

### Prompt and completion leakage

Status: Controlled. Requirement: THR-CONTENT.

Attack path: someone with access to the evidence store or the traces reads prompts and completions.

Control: records hold routing inputs, hashes and metadata, never content. Content capture is a declared relaxation and a widening change, stored in a separate bucket under its own key. Telemetry carries the same metadata as the records and no content.

Proving tests: `test_evidence_and_replay.py::test_records_carry_routing_inputs_never_content`.

Residual risk: providers see content. That is the caller's choice of what to send, governed by the data-class filters.

### Identity and privilege abuse (ASI03)

Status: Controlled. Requirement: THR-PRIVILEGE.

Attack path: a compromised router task, or a caller, uses the router's provider permissions or forwards its own credentials to reach models outside the catalog.

Control: the task role may invoke only the ARNs the catalog lists, generated by Terraform. Tenant keys expire. The router never forwards a caller's credentials to a provider. Adapters send only the deployment's own key and the trace context.

Proving tests: `test_telemetry.py::test_the_openai_compatible_adapter_sends_traceparent_and_no_caller_credentials`. The generated IAM is proved in batch 5.

Residual risk: until batch 5, the role scoping exists only as a requirement.

### Agentic supply chain (ASI04): an unapproved model or provider endpoint enters the path

Status: Controlled. Requirement: THR-SUPPLY-CHAIN-MODEL.

Attack path: an unapproved model or provider endpoint enters the request path through a catalog edit or a provider-side change.

Control: catalog entries need `approval_ref` and pass governance review. IAM and the egress allowlist are generated from the catalog, and a provider reporting a model outside the catalog fails the request with 502 `E_MODEL_MISMATCH`.

Proving tests: `test_lint.py::test_schema_and_governance_violations_fail`. Generated IAM and the allowlist are proved in batch 5.

Residual risk: a reviewer can approve a bad entry. Review is the control, and the record names the approvers.

### Cascading failures (ASI08)

Status: Controlled. Requirement: THR-CASCADE.

Attack path: one provider's throttling or outage pushes retries onto the next provider and takes it down too.

Control: per-tenant retry budgets, per-model breakers, request deadlines and fail-closed defaults.

Proving tests: `test_runtime.py::test_the_retry_budget_caps_retries_during_a_throttle_storm`, `test_runtime.py::test_the_deadline_ends_dispatch_with_504`.

Residual risk: breakers are local to each task, so tasks can disagree briefly about a model's health.

### Goal hijack and tool misuse (ASI01, ASI02)

Status: Passed through.

Attack path: model output or a tool call carries instructions that redirect the calling agent.

Control: none in the router. Tool calls and model output pass through unmodified and are untrusted input for the caller.

Proving tests: none. This is a stated boundary.

Residual risk: all of it sits with the caller. The router never routes on prompt content (P7), so it cannot be steered by injected text either.

### Rogue agents (ASI10)

Status: Passed through, recorded.

Attack path: an agent loops, escalates its own spend or probes refusals.

Control: out of scope as a prevention. Per-tenant refusals and spend are recorded, and budget burn and refusal spikes are detections (section 7.2).

Proving tests: the detections are built in batch 5.

Residual risk: the router sees only refusal and spend anomalies, not intent.

### Provider key exposure

Status: Controlled.

Attack path: a provider key leaks through the repository, a log or a client.

Control: keys live in Secrets Manager in the AWS reference and in the deployment's environment locally, read by name. They are never in the repository or a client, and the adapter reads the key once when it is built.

Proving tests: `test_adapters.py::test_openai_reads_its_key_from_the_deployment_environment`.

Residual risk: whoever can read the deployment's environment can read the key.

### Policy or catalog tampering

Status: Controlled, recorded. Requirement: THR-CONFIG-TAMPER.

Attack path: someone changes the policy or catalog outside review to widen what the router does.

Control: only the deploy pipeline role writes config or sets the pinned hash. Every decision record carries `policy_sha256`, `catalog_sha256` and the commit, pull request and approvers behind them, and a hash change outside a deployment is a detection.

Proving tests: `test_evidence_and_replay.py::test_replay_refuses_a_different_policy_or_catalog`. The pipeline-only write path is proved in batch 5.

Residual risk: a compromised pipeline is a compromised control. Its runs are themselves reviewed changes.

### Kill-switch or credential tampering by a compromised task

Status: Controlled, recorded. Requirement: THR-KILL-SWITCH.

Attack path: a compromised task unblocks a model, re-enables a tenant or restores a revoked key.

Control: the control-plane table is read-only to the task role, every write is logged, and a write with no recorded activation is a detection.

Proving tests: `test_review_regressions.py::test_kill_switch_blocks_models_and_disables_tenants`, `test_faults.py::test_a_revoked_key_is_refused_within_one_refresh`. The read-only role is proved in batch 5.

Residual risk: the platform operator role can write. That is its job, and its writes are logged.

### Evidence tampering or truncation

Status: Recorded. Requirement: THR-EVIDENCE-TAMPER.

Attack path: someone edits, deletes or truncates records to hide a call.

Control: sequence numbers, hash links, epochs linked across restarts, and minute-level chain-head manifests in Object Lock under a separate writer role.

Proving tests: `test_evidence_and_replay.py::test_tampering_and_truncation_are_detected`, `test_evidence_and_replay.py::test_intact_chain_verifies`.

Residual risk: see the window described under residual risks below.

### Catalog boundary probing through refusals

Status: Controlled. Requirement: THR-BOUNDARY-PROBE.

Attack path: a caller learns which models exist by reading refusal details.

Control: refusals list codes only for candidates within the tenant's entitlement. Full detail is available to policy authors through `explain`.

Proving tests: `test_server.py::test_refusals_name_only_models_the_tenant_could_ever_use`.

Residual risk: a tenant learns about models it could reach, which it is entitled to know.

### Compromised task reaching the internet

Status: Controlled. Requirement: THR-EGRESS.

Attack path: a compromised task exfiltrates data or calls an unapproved endpoint.

Control: no internet egress for Bedrock-only catalogs. Otherwise a firewall allowlist generated from the catalog, on by default. Turning it off is a declared, approved exception.

Proving tests: proved in batch 5.

Residual risk: an allowlisted provider endpoint can still receive data the task chooses to send.

### Dependency or image compromise

Status: Controlled. Requirement: THR-DEPENDENCY.

Attack path: a poisoned dependency or image runs inside the router.

Control: locked dependencies (`uv.lock`, installed with `--locked`, including in the image), Actions pinned to commit SHAs, secret scanning and CodeQL in CI today. SBOM generation and signed images with SLSA provenance verified at deploy arrive with the AWS reference.

Proving tests: CI's `--locked` install, and batch 5 for signing and provenance.

Residual risk: the local gateway image is built from a public base image by tag. Adopters should pin it by digest in their own registry.

## Residual risks

These are the five residual risks Appendix D states. Each is accepted by design or bounded by a control above.

1. A caller with a legitimate high entitlement can still route correctly classified restricted data. That is the entitlement working as intended.
2. Tool calls and model output are passed through and remain the caller's responsibility.
3. The router's availability is bounded by its Region's DynamoDB, S3 and EFS.
4. Records written in the last minute before a manifest, and records still in the EFS buffer, could be altered by a compromised task before anchoring. The sequence numbers and the next manifest would expose that, but would not prevent it.
5. Rogue agent behavior is detected only through the refusal and spend anomalies the router can see.
