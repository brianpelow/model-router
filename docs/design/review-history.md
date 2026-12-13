# Review history: framework v1.0

The framework in [`docs/framework.md`](../framework.md) was reviewed before acceptance by a panel of ten independent lenses, over three rounds. Each lens graded the document against its own rubric, listed findings with a severity and a proposed fix, and regraded the revised version. Every regrade came from a reviewer who had not written the document or any earlier review. Fixes raised in the final round were applied after it and checked by a separate verifier.

## Lenses

Architecture, agentic software engineering, reliability and operations, security engineering, risk and model governance, product, financial management, executive, narrative, and the practitioner engineer who has to use the result.

## Grade history

| Lens | Round 1 | Round 2 | Round 3 | After final fixes |
|---|---|---|---|---|
| Architecture | B+ | B+ | A- | A |
| Agentic software engineering | B | B+ | A- | A |
| Reliability and operations | B+ | A- | A- | A |
| Security engineering | B | B+ | A- | A |
| Risk and model governance | B+ | A- | A- | A |
| Product | B | A- | A | A |
| Financial management | B+ | A- | A- | A |
| Executive | B+ | A- | A | A |
| Narrative | B+ | A- | A- | A |
| Practitioner engineer | B+ | A- | A | A |

The final column records that each reviewer's own stated conditions for an A were met by the final fixes, as confirmed by the verifier. Those lenses were not graded a fourth time, because the process caps review at three rounds.

## What the review changed

**Round 1 (v0.1 to v0.2), about 85 findings merged into about 40 changes.** The two critical findings were that the decision record was written after dispatch, which broke the principle that no call goes out without evidence, and that budgets were checked before the call but debited after it, which let concurrent requests overspend. Records are now written durably before dispatch, and budgets are reserved at worst-case cost. The round also added session affinity for agent loops, observe mode, tiered review of policy changes by what a change widens, a kill switch, credential expiry, a bypass reconciliation, the FOCUS 1.5 cost export, a fixed and variable cost model, an SDK-safe error contract, users with outcome measures, release increments with stop criteria, and diagrams.

**Round 2 (v0.2 to v0.3), about 30 changes.** Most findings were defects the first revision introduced: a budget hold not sized for fallback, an ambiguous durable commit point, a kill switch stored where the router could write it, an optional egress firewall, and a schedule that built the AWS release before its adoption gate could fire. The hold is now sized across the ranked set and attempts, the commit point is a synced append, the control-plane table is read-only to the router, the firewall is on by default for third-party providers, and the AWS release waits for the adoption signal.

**Round 3 (v0.3 to v1.0), about 20 minor fixes.** Session pin precedence, a fencing token for buffer leases, a fail-closed limit when the control-plane table is unreachable, a deployment-level firewall exception, time-boxed observe mode, people cost in showback, and corrected firewall and NAT pricing.

## How the document changes from here

The framework is the single normative source for this repository. A change to a requirement needs an ADR in `docs/adr/` and a version bump, and earlier versions are kept under `docs/framework/versions/`.
