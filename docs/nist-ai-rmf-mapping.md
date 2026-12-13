# NIST AI RMF mapping

This maps each control objective in framework section 8.3 to the functions and categories of the NIST AI Risk Management Framework 1.0 (AI 100-1) and its generative AI profile (NIST AI 600-1). It shows which evidence the router produces toward each category. It does not attest that any deployment satisfies the framework or any regulation; adopters own that determination.

Context, as of December 13, 2026 (framework 8.5): the router is deterministic logic and is governed as a configuration-driven control. The models it routes to are governed by the adopter's AI risk framework. In US banking, SR 26-2 and OCC Bulletin 2026-13 (April 17, 2026) replaced SR 11-7, are non-binding guidance, and place generative and agentic AI outside their scope. NIST released a draft successor to the AI RMF, SP 2400-101 (SI RMF 2.0), on December 9, 2026, with comments due February 8, 2027. AI RMF 1.0 remains the reference until the successor is final, and this mapping will be redone then.

Categories are cited at the category level (for example GOVERN 6), which is stable across the framework's subcategory revisions.

## Mapping

| Control objective (8.3) | GOVERN | MAP | MEASURE | MANAGE | Router evidence |
|---|---|---|---|---|---|
| Only approved models are used | GOVERN 1, GOVERN 6 | MAP 4 | | MANAGE 3 | Catalog hash on every decision, catalog governance fields enforced by lint, generated IAM (batch 5), reconciliation report (batch 5) |
| Restricted data reaches only approved models | GOVERN 1 | MAP 4 | MEASURE 2 | MANAGE 1 | Elimination codes per decision, `E_DATA_CLASS` and `E_RESIDENCY` counts per tenant, and the exceptions report for observe-mode tenants (batch 5) |
| Spend stays within approved limits | GOVERN 1 | MAP 3 | MEASURE 3 | MANAGE 2 | Reservation and settlement on every decision and outcome, the FOCUS 1.5 cost export |
| Routing changes are reviewed | GOVERN 2, GOVERN 4 | | | MANAGE 4 | `config_provenance` on every decision (commit, pull request, approvers), change classes from `router lint --diff` |
| Decisions are explainable after the fact | GOVERN 1 | | MEASURE 2, MEASURE 3 | MANAGE 4 | `router replay`, `router explain`, decision records with the state snapshot |
| Every model call is recorded | GOVERN 1 | | MEASURE 3 | MANAGE 4 | Two-phase records, hash chain with sequence numbers, chain-head manifests, `router verify` |
| Exceptions are visible | GOVERN 1, GOVERN 2 | | MEASURE 3 | MANAGE 1 | Relaxations declared in policy (observe mode, fail-open, content capture, egress firewall off), the daily exceptions report (batch 5) |
| Provider concentration is known | GOVERN 6 | MAP 4 | | MANAGE 3 | Single-provider lint warning, `router simulate --block-provider` report |

## The categories used

- GOVERN 1. Policies, processes, procedures and practices for mapping, measuring and managing AI risk are in place, transparent and implemented.
- GOVERN 2. Accountability structures are in place so the right people are responsible for mapping, measuring and managing AI risk.
- GOVERN 4. Teams are committed to a culture that considers and communicates AI risk.
- GOVERN 6. Policies and procedures address AI risks from third-party software, data and supply chains.
- MAP 3. AI capabilities, targeted usage, goals, and expected benefits and costs are understood.
- MAP 4. Risks and benefits are mapped for all components of the AI system, including third-party software and data.
- MEASURE 2. AI systems are evaluated for trustworthy characteristics.
- MEASURE 3. Mechanisms for tracking identified AI risks over time are in place.
- MANAGE 1. AI risks based on assessments and other analytical output are prioritized, responded to and managed.
- MANAGE 2. Strategies to maximize AI benefits and minimize negative impacts are planned, prepared, implemented, documented and informed by input from relevant AI actors.
- MANAGE 3. AI risks and benefits from third-party entities are managed.
- MANAGE 4. Risk treatments, including response and recovery, and communication plans for identified and measured AI risks are documented and monitored regularly.

## What the router does not cover

Model evaluation, bias and content risk belong to the models and to the adopter's evaluation program. The router records the quality tier and the evidence reference an adopter declares (section 3.1) and never invents quality. Tool calls and model output pass through to the caller (section 7.1).
