# ADR 0016: Decisions made while building the durability path

- Status: Accepted with framework v1.5
- Date: 2026-12-13
- Framework: v1.5

## Context

Batch 4b built reference implementations of the evidence path behind the commit point and of the control-plane cache, plus the fault-injection suite that framework section 13 lists for batch 4. The evidence path is the buffer, the flusher, the lease and the manifests. Sections 3.4 and 6.3 say what must happen on each fault. They leave the storage layout, the lease and fencing rules, and the code for a stale control plane open. AGENTS.md requires each one to be recorded. Batch 5 builds the AWS versions (EFS, S3 Object Lock, DynamoDB) against the same contracts.

## Decision

1. **The buffer is the commit point.** A record is committed once its append to the writer's buffer is synced. The buffer holds at most `capacity` records that have not been flushed. A deployment sizes it for 30 minutes of peak traffic: two records per request, times the peak request rate, times 1,800 seconds. When the buffer is full or unreachable, the append fails and the request is refused with 503 `E_EVIDENCE_UNAVAILABLE` before anything is dispatched (P5).
2. **Flushing is at-least-once and write-once.** The flusher copies pending records in batches, one chain epoch per object, under the key `chains/<writer>/<epoch>/<first>-<last>.jsonl`. Objects cannot be overwritten, as under Object Lock. The flushed count is written after the object, so a crash between the two re-puts the same key on restart. The existing object is accepted as already flushed. While the object store is down, records stay buffered and nothing is lost.
3. **Manifests anchor only what is stored.** A chain-head manifest is published only when nothing is pending. Its head is therefore always a record the store already holds, and a verifier can check it.
4. **One task owns a buffer, by lease, with fencing.** Acquiring a lease returns a fencing token that only grows and is never reused. A lease can be acquired when it is free or expired, and renewed only before it expires. Once expired, it must be re-acquired, which issues a new token. The buffer refuses appends and flush marks from any token but the latest. The object store refuses any write with a token older than the latest it has seen for that buffer. A task that lost its lease therefore can neither record nor flush, so it dispatches nothing. A replacement task flushes the buffered records under the original `writer_id` and epoch, then continues the same chain from the buffered head. The result has no gap and no fork. The lease time-to-live must exceed the renewal interval by a margin. The reference uses 30 seconds with renewal every 10.
5. **The control plane has an age limit.** Tasks re-read the control-plane table every 10 seconds. When a read fails, the last entries stay in force until `control_plane_cache_seconds` (60 by default) have passed since the last good read. After that every request is refused. An alarm fires on the first failed refresh of each outage. The entries are blocked models, disabled tenants and revoked key hashes. They add to whatever the state store reports and never replace it. A fail-open tenant uses the same cached entries, so fail-open never outlives the age limit on revocations.
6. **A new response code.** `E_CONTROL_PLANE_UNAVAILABLE` (503, retryable, with `Retry-After`) means the control-plane entries are past their age limit, so revocations cannot be confirmed. It is returned before any decision exists, with `decision_id: null` and no record. A revoked key is refused with 401 `E_UNAUTHENTICATED` within one refresh.
7. **Crash after dispatch reuses reconciliation.** A task that dies mid-call leaves a durable decision record and a hold. The expired-hold reconciler from batch 3 settles the hold in full and writes a synthesized outcome on the same chain, so the completeness check and the chain both stay whole.

## Consequences

Batch 4 is complete: every requirement verified in batches 1 to 4 has a test that names it, and the fault-injection suite in `tests/test_faults.py` covers every fault in the section 13 list. The batch 5 AWS path must satisfy the same contracts. Those contracts are a synced append that refuses when full, write-once objects, monotonic fencing tokens checked at the buffer and the store, and an age-limited control-plane read.
