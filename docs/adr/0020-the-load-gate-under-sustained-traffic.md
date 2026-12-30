# ADR 0020: Holding the load gate under sustained traffic

- Status: Accepted. No change to the framework text.
- Date: 2026-12-30
- Framework: v1.6

## Context

The batch 6 load gate, p99 router-added latency under 25 ms at 200 requests per second against a provider that takes one second per call, passed in CI on December 13 and 20. On December 30 it failed on main with no code change: p99 of 1.4 to 3 s in CI, and the same in the build workspace. Latency was fine for the first seconds of a run and at 150 requests per second, then collapsed. The causes were found by profiling the running gateway, and none was specific to one machine. Each one left too little margin, so the gate turned on how fast a given runner was that day.

## Decision

1. **No per-request work grows with traffic.** The rate limiter summed every request in its 60-second window, the breaker recounted every outcome in its window, and the budget check added up every open hold. At 200 requests per second that is up to 12,000 entries per request, mostly inside the state store's lock, so total work grew with the square of the rate. Each is now a running total, updated as entries enter and leave its window. Property tests check that every total always equals a recount.
2. **Every worker thread is started before the first request.** The async library started a worker thread from the event loop whenever all were busy, and retired idle ones after 10 seconds. `Thread.start` waits until the new thread runs, and with hundreds of threads competing for the interpreter lock that took seconds, during which no connection was served. The gateway now runs requests on its own pool with every thread already started, and pre-starts the dispatch pool the same way. Both are sized by `MR_MAX_CONCURRENCY`, so a deployment holds that many idle threads in each pool. An app built directly with `create_app`, as tests and embedders do, defaults to 32 and should pass its real figure.
3. **Evidence commits are grouped.** Each record waited for its own synced append behind one lock, which capped throughput at the disk's sync rate under load. A record that arrives while a commit is in progress now joins the next one: the committer seals every waiting record in arrival order and writes them with one synced append. Each write still returns only after its own record is durable, so P5 holds, and the chain order is the order records arrived. A failed commit fails every record in it and leaves the chain head where it was, as a single failed append did. A sink that only defines single appends, or that overrides `append` below the class that defines `append_many`, is committed one record at a time as before. Without grouping, p99 at 200 requests per second was 61 to 72 ms.
4. **Settled holds are forgotten once no late settle can reach them.** The store kept every settled hold so that a request settling after the reconciler could be trued up. Nothing removed them, so a long-running gateway grew by one entry per request. A settled hold is now dropped an hour after its hold expired, well past any request deadline.
5. **The load generator does not distort what it measures.** One HTTP client held up to 1,000 connections and kept at most 200 idle. Its connection pool checks every open connection on each request, so the client became the bottleneck and released requests in bursts. The 200-connection idle cap was also below the roughly 210 requests in flight, so connections were constantly closed and reopened. Requests are now spread over eight clients, each keeping enough idle connections for its share. The gate itself is unchanged.

## Consequences

In the build workspace (two cores, with the load generator on the same machine), two 60-second runs at 200 requests per second gave p50 1.6 to 1.8 ms and p99 10.6 to 13.6 ms. Peak in flight was 221 to 224 and no request failed. The same choices apply to the batch 5 tasks: no per-request scan of a window or of all holds, no thread start on the event loop, and grouped commits to the evidence buffer. `tests/test_load_regressions.py` holds each fix in place.
