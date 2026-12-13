# ADR 0017: Decisions from the independent review of batch 4b

- Status: Accepted with framework v1.5
- Date: 2026-12-13
- Framework: v1.5

## Context

A reviewer who did not build batch 4b reproduced two critical findings, five major and three minor. Each was reproduced with a script before it was reported. The two critical findings were a duplicated chain after a flusher crash and a chain fork by a task that had lost its lease. Fixing them settled nine points that ADR 0016 left open or got wrong. The item numbers below are the ones code comments cite.

## Decision

1. **Objects are keyed by their first sequence.** A chain object's key is `chains/<writer>/<epoch>/<first>.jsonl`. After a crash between a put and its mark, the restart builds the same key even if more records were appended since. It reads the existing object, checks that its record hashes match the buffer, and advances the mark by the object's own count. If the hashes differ, that is an integrity error, never a silent skip.
2. **The fence is in the storage.** Each buffer has an owner file holding the fencing token of the task that claimed it. Every append, mark and claim takes an exclusive `flock` on the buffer's lock file, then checks the owner file, then writes and syncs. The check and the write are one step for every task on every host. A task that lost its lease cannot append even if it passed a check a moment earlier. Linux maps `flock` to NFS byte-range locks, which EFS honors. A new owner claims the buffer before reading its head.
3. **The mark is absolute and compare-and-set.** `mark_flushed(upto, expected)` succeeds only if the flushed count is still `expected`, and the flusher holds a lock. Concurrent flushes cannot advance it twice, so a manifest never anchors a head the store lacks.
4. **The store's fence is raised at takeover, and keys are scoped.** A new owner raises the object store's fence for the buffer before it writes anything. The old owner's token is refused even if it reaches the store first. A writer may put keys only under its own `chains/<buffer_id>/` and `manifests/<buffer_id>/` prefixes.
5. **Control-plane entries add to the store's kill switch in fail-open too.** When the state store is down, a fail-open snapshot uses the cached control-plane entries plus the store's last kill-switch entries, never one in place of the other.
6. **The buffer poisons itself when a rollback fails.** It applies the rule `FileSink` already follows (ADR 0013, item 3). After a failed append it truncates and syncs. If that fails, it refuses every later append rather than reuse a sequence.
7. **A lost outcome leaves its hold for reconciliation.** If the outcome record cannot be written, for example because the task lost its buffer lease mid-call, the hold is not settled. The expired-hold reconciler, run by whichever task owns the chain now, settles it in full. It also writes the synthesized outcome that completes the record. This amends ADR 0012 item 6, under which such a hold was settled from reported usage and the decision stayed without an outcome.
8. **A decision is admitted only with room for its outcome.** A decision that will dispatch reserves one buffer slot for its outcome, so a full buffer refuses new requests rather than strand the outcomes of requests already in flight.
9. **A hanging control-plane read delays one request at most.** One caller refreshes at a time, outside the lock, and gives up after `read_timeout_s` (2 seconds by default), which counts as a failed refresh. Every other request is served from the cache meanwhile.

## Review

The reviewer confirmed the following:

- Lease tokens never repeat and only grow.
- A lease cannot be renewed after it expires.
- The lease-contention test passes because of fencing.
- The throttle-storm bound depends on the breakers.
- A full buffer, an unavailable buffer and a lost lease each refuse with no dispatch.
- Concurrent requests through one buffer keep an intact chain.
- The control-plane cache refuses past its age limit, alarms once per outage, and enforces revocations in every path.

`tests/test_review4b_regressions.py` reproduces each finding with the reviewer's scenario. That includes a concurrent writer that keeps appending while another task claims the buffer.
