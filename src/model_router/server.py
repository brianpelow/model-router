"""The Chat Completions ingress (framework sections 3.3, 4.1 step 1, 10.3 and Appendix B).

Needs the `server` extra. This module is the only place FastAPI is imported (P6): it
authenticates the caller, translates the body into a canonical request, hands the
routing inputs to the router and turns the result back into what a stock OpenAI SDK
expects, errors included. The router is synchronous, so each call runs in the worker
thread pool and never blocks the event loop. Batch 6 adds a runnable deployment.
"""

from __future__ import annotations

import asyncio
import gc
import json
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .adapters.base import Delta, StreamEnd
from .canonical import BadRequest, ChatRequest, estimate_input_tokens, parse_chat_completions
from .control import ControlPlaneStale
from .engine import Decision, decide
from .keys import KeyStore, key_hash
from .model import Policy
from .model import Request as RouteRequest
from .pipeline import Result, Router, StreamFailure, StreamStart
from .state import StateUnavailable

CONTRACT_VERSION = "1"
# Requests the gateway serves at once. Each holds a worker thread for the whole provider
# call, and a provider attempt runs on a second thread under its timeout, so both pools
# are sized to this. It must exceed the request rate times the slowest expected provider
# latency, or requests queue for a thread and that wait is router-added latency (ADR 0019).
DEFAULT_MAX_CONCURRENCY = 1024  # the running gateway, MR_MAX_CONCURRENCY
# An app built directly with create_app, as tests and embedders do. Every pool thread is
# started up front (ADR 0020), so the default stays small; pass the real figure.
EMBEDDED_CONCURRENCY = 32
GC_THRESHOLDS = (50_000, 50, 1_000)
ATTESTER_HEADER = "x-attester-key"
ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    402: "budget_exhausted",
    422: "no_eligible_model",
    429: "rate_limit_error",
    502: "provider_error",
    503: "service_unavailable",
    504: "timeout",
}
MESSAGES = {
    "E_UNAUTHENTICATED": "A valid, unexpired API key is required.",
    "E_BAD_REQUEST": "The request body is malformed or uses something the router does not support.",
    "E_BAD_HEADER": "A routing header is unknown or has a value the policy does not allow.",
    "E_ENTITLEMENT": "The request is outside the tenant's entitlement.",
    "E_UNDECLARED_ATTRIBUTE": "A routing attribute is not declared in the policy.",
    "E_BUDGET": "The tenant's budget cannot cover this request.",
    "E_NO_ELIGIBLE": "No model the policy allows can serve this request.",
    "E_RATE_LIMITED": "The tenant's rate limit was reached.",
    "E_ALL_UNAVAILABLE": "Every eligible model is unavailable right now.",
    "E_EVIDENCE_UNAVAILABLE": "The decision could not be recorded, so nothing was sent.",
    "E_STATE_UNAVAILABLE": "Routing state is unavailable, so nothing was sent.",
    "E_CONTROL_PLANE_UNAVAILABLE": "Revocations could not be confirmed recently enough, so "
    "nothing was sent.",
    "E_DEADLINE": "The request deadline passed before a model answered.",
    "E_MODEL_MISMATCH": "The provider reported a model outside the catalog.",
    "E_PROVIDER_REJECTED": "The provider rejected the request.",
    "E_STREAM_INTERRUPTED": "The stream ended before the response was complete.",
}


def _entitled(model, tenant, policy: Policy) -> bool:
    """Could this tenant ever use this model? Refusals name only such models, so a caller
    cannot map the rest of the catalog by probing (THR-BOUNDARY-PROBE)."""
    top = policy.class_rank(policy.tenant_max_class(tenant))
    classes = {c for c in model.data_classes_allowed if c in policy.data_classes}
    reachable = any(policy.class_rank(c) <= top for c in classes)
    return reachable and set(model.residency) <= tenant.residency


def refusal_detail(decision: Decision | None, router: Router) -> dict:
    """The matched rule, entitled eliminations and attribute provenance (Appendix B)."""
    if decision is None:
        return {}
    tenant = router.policy.tenants.get(decision.tenant)
    eliminated = [
        {"model": e.model, "code": e.code}
        for e in decision.eliminated
        if tenant is not None
        and e.model in router.catalog.models
        and _entitled(router.catalog.models[e.model], tenant, router.policy)
    ]
    return {
        "rule_id": decision.rule_id,
        "eliminated": eliminated,
        "attributes": {
            name: {"value": value, "provenance": prov}
            for name, (value, prov) in decision.attributes.items()
        },
    }


def error_body(status: int, code: str, decision_id: str | None, detail: dict) -> dict:
    return {
        "error": {
            "type": ERROR_TYPES.get(status, "error"),
            "code": code,
            "message": MESSAGES.get(code, code),
            "decision_id": decision_id,
            **detail,
        }
    }


def error_response(status, code, decision_id=None, detail=None, retry_after=None) -> Response:
    headers = {}
    if decision_id:
        headers["X-Route-Decision-Id"] = decision_id
    if retry_after is not None:
        headers["Retry-After"] = str(max(1, round(retry_after)))
    return JSONResponse(error_body(status, code, decision_id, detail or {}), status, headers)


def _completion_body(result: Result, created: int) -> dict:
    completion = result.completion
    served = next(a for a in result.attempts if a.model == result.served_by and a.outcome == "ok")
    message = {"role": "assistant", "content": completion.content}
    if completion.tool_calls:
        message["tool_calls"] = completion.tool_calls
    return {
        "id": f"chatcmpl-{result.decision_id}",
        "object": "chat.completion",
        "created": created,
        "model": result.served_by,
        "decision_id": result.decision_id,
        "choices": [{"index": 0, "message": message, "finish_reason": completion.finish_reason}],
        "usage": {
            "prompt_tokens": served.input_tokens,
            "completion_tokens": served.output_tokens,
            "total_tokens": served.input_tokens + served.output_tokens,
        },
    }


def _sse(obj) -> str:
    return f"data: {obj if isinstance(obj, str) else json.dumps(obj)}\n\n"


def _stream_body(
    first: StreamStart, events: Iterator, decision_id: str, created: int, payload: ChatRequest
) -> Iterator[str]:
    base = {
        "id": f"chatcmpl-{decision_id}",
        "object": "chat.completion.chunk",
        "created": created,
        "model": first.model,
    }
    try:
        for event in events:
            if isinstance(event, Delta):
                delta = {}
                if event.content is not None:
                    delta["content"] = event.content
                if event.tool_calls:
                    delta["tool_calls"] = event.tool_calls
                yield _sse({**base, "choices": [{"index": 0, "delta": delta,
                                                 "finish_reason": None}]})  # fmt: skip
            elif isinstance(event, StreamEnd):
                done = {"index": 0, "delta": {}, "finish_reason": event.finish_reason}
                yield _sse({**base, "choices": [done]})
                if payload.include_usage:
                    u = event.usage
                    yield _sse({**base, "choices": [], "usage": {
                        "prompt_tokens": u.input_tokens, "completion_tokens": u.output_tokens,
                        "total_tokens": u.input_tokens + u.output_tokens}})  # fmt: skip
                yield _sse("[DONE]")
                return
            elif isinstance(event, StreamFailure):
                yield _sse(error_body(event.status, event.code, decision_id, {}))
                return
    finally:
        close = getattr(events, "close", None)
        if close:
            close()


def started_pool(size: int, name: str) -> ThreadPoolExecutor:
    """A thread pool with all `size` threads already running and idle.

    A pool that starts threads on demand starts them from whoever submits the work. For
    the request pool that is the event loop, and `Thread.start` waits until the new
    thread runs. With hundreds of requests in flight, a new thread can wait seconds for
    the interpreter lock, and every connection waits with it. Under load that stall feeds
    itself: queued requests need more threads, which take longer to start (ADR 0020).
    """
    pool = ThreadPoolExecutor(max_workers=size, thread_name_prefix=name)
    gate, ready = threading.Event(), threading.Semaphore(0)

    def hold() -> None:
        ready.release()
        gate.wait()

    for _ in range(size):
        pool.submit(hold)  # every thread is busy, so each submit starts a new one
    for _ in range(size):
        ready.acquire()
    gate.set()
    return pool


class _Pool:
    """A `started_pool` that is built on first use and can be shut down.

    The app starts it in lifespan startup, so a served app never starts a thread while
    serving. An app used without lifespan, as some tests and embedders do, starts it on
    first use instead. Lifespan shutdown stops it (ADR 0020).
    """

    def __init__(self, size: int, name: str):
        self.size, self.name = size, name
        self._pool: ThreadPoolExecutor | None = None
        self._lock = threading.Lock()

    def start(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = started_pool(self.size, self.name)
            return self._pool

    def submit(self, fn, /, *args, **kwargs):
        pool = self._pool or self.start()
        return pool.submit(fn, *args, **kwargs)

    def shutdown(self, wait: bool = False) -> None:
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=wait)


def create_app(
    router: Router,
    keys: KeyStore,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    on_shutdown: Callable[[], None] | None = None,
    max_concurrency: int = EMBEDDED_CONCURRENCY,
) -> FastAPI:
    dispatch = None
    if router.executor is None:
        # Provider calls get a real-time limit at the attempt timeout, whatever the
        # adapter's own transport does (ADR 0015, item 12).
        router.executor = dispatch = _Pool(max_concurrency, "dispatch")
    # The router's own worker pool, instead of the framework default of 40 threads. Every
    # thread is started at app startup, before the first request, so the event loop never
    # starts a thread while serving (ADR 0020).
    workers = _Pool(max_concurrency, "request")

    async def in_worker(fn, *args):
        pool = workers._pool or workers.start()
        return await asyncio.get_running_loop().run_in_executor(pool, partial(fn, *args))

    @asynccontextmanager
    async def lifespan(_app):
        workers.start()
        if dispatch is not None:
            dispatch.start()
        try:
            yield
        finally:
            # Flush telemetry and stop background work. Uvicorn re-raises the stop signal
            # once shutdown completes, so atexit handlers cannot be relied on.
            if on_shutdown is not None:
                await run_in_threadpool(on_shutdown)
            workers.shutdown(wait=False)
            if dispatch is not None:
                dispatch.shutdown(wait=False)

    app = FastAPI(title="model-router", docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.get("/healthz")
    async def healthz():  # async, so no probe ever runs on the framework's thread pool
        return {"status": "ok"}

    @app.post("/v1/chat/completions")
    async def chat_completions(http: Request):
        # Router-added latency is measured from here to the first dispatch (section 6.1).
        received = router.timer()
        now = clock()
        auth = http.headers.get("authorization", "")
        key = auth[7:].strip() if auth.lower().startswith("bearer ") else None
        revoked: frozenset[str] = frozenset()
        if router.control_plane is not None:
            try:
                revoked = router.control_plane.entries().revoked_keys
            except ControlPlaneStale:
                return error_response(503, "E_CONTROL_PLANE_UNAVAILABLE", retry_after=1.0)
        tenant = keys.resolve(key, "tenant", now)
        if tenant is None or key_hash(key) in revoked:
            # A revocation in the control plane takes effect within one refresh (7.2).
            return error_response(401, "E_UNAUTHENTICATED")
        limit = router.policy.max_request_bytes
        declared = http.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            return error_response(400, "E_BAD_REQUEST", detail={"limit_bytes": limit})
        # Read incrementally and stop past the limit, so a chunked body with no
        # Content-Length cannot make the router buffer it all (ADR 0015, item 10).
        chunks, size = [], 0
        async for chunk in http.stream():
            size += len(chunk)
            if size > limit:
                return error_response(400, "E_BAD_REQUEST", detail={"limit_bytes": limit})
            chunks.append(chunk)
        raw = b"".join(chunks)
        try:
            payload = parse_chat_completions(json.loads(raw))
        except (ValueError, BadRequest) as exc:
            return error_response(400, "E_BAD_REQUEST", detail={"reason": str(exc)[:200]})
        # The caller's trace context, joined by the router and passed on to providers (3.4).
        payload = replace(payload, traceparent=http.headers.get("traceparent"))
        headers = {}
        for name, value in http.headers.items():
            name = name.lower()
            if not name.startswith("x-route-"):
                continue
            if name in headers:
                # A repeated routing header has no single value to trust (ADR 0013 item 5,
                # ADR 0015 item 11).
                return error_response(400, "E_BAD_HEADER", detail={"header": name})
            headers[name] = value
        version = headers.get("x-route-version")
        if version is not None and version != CONTRACT_VERSION:
            return error_response(400, "E_BAD_HEADER", detail={"supported": CONTRACT_VERSION})
        attester = None
        if http.headers.get(ATTESTER_HEADER):
            attester = keys.resolve(http.headers[ATTESTER_HEADER], "attester", now)
            if attester is None or key_hash(http.headers[ATTESTER_HEADER]) in revoked:
                return error_response(401, "E_UNAUTHENTICATED")
        request = RouteRequest(
            tenant,
            headers,
            estimate_input_tokens(payload),
            payload.max_tokens,
            payload.model,
            attester,
            payload.capabilities(),
        )
        if headers.get("x-route-dry-run", "").lower() in ("1", "true"):
            return await in_worker(_dry_run, router, request, now)
        created = int(time.time())
        if payload.stream:
            result = await in_worker(router.stream, request, payload, received)
            if result.events is None:
                return _refused(router, result)
            first = await in_worker(next, result.events, None)
            if isinstance(first, StreamFailure) or first is None:
                status, code = (first.status, first.code) if first else (503, "E_ALL_UNAVAILABLE")
                retry = 1.0 if status == 503 else None
                return error_response(status, code, result.decision_id,
                                      refusal_detail(result.decision, router), retry)  # fmt: skip
            response_headers = {
                "X-Route-Decision-Id": result.decision_id,
                "X-Route-Model": first.model,
                "Cache-Control": "no-cache",
            }
            return StreamingResponse(
                _in_worker_iter(
                    _stream_body(first, result.events, result.decision_id, created, payload),
                    in_worker,
                ),
                media_type="text/event-stream",
                headers=response_headers,
            )
        result = await in_worker(router.handle, request, payload, received)
        if result.status != 200:
            return _refused(router, result)
        return JSONResponse(
            _completion_body(result, created),
            headers={"X-Route-Decision-Id": result.decision_id, "X-Route-Model": result.served_by},
        )

    return app


async def _in_worker_iter(events: Iterator[str], in_worker):
    """Pull a blocking stream on the router's worker pool, so a stream never waits for
    the framework's default pool. Closing it closes the underlying stream."""
    done = object()
    try:
        while True:
            chunk = await in_worker(next, events, done)
            if chunk is done:
                return
            yield chunk
    finally:
        await in_worker(events.close)


def _refused(router: Router, result: Result) -> Response:
    return error_response(
        result.status,
        result.refusal.code,
        result.decision_id,
        refusal_detail(result.decision, router),
        result.retry_after_s,
    )


def _dry_run(router: Router, request: RouteRequest, now: datetime) -> Response:
    """Section 3.3: the decision without dispatch or record. Reserves nothing."""
    session = request.headers.get("x-route-session")
    try:
        snapshot = router.store.snapshot(request.tenant, session, now)
    except StateUnavailable:
        return error_response(503, "E_STATE_UNAVAILABLE", retry_after=1.0)
    local_open = router.breakers.unavailable(router.timer())
    snapshot = replace(snapshot, breakers_open=snapshot.breakers_open | local_open)
    if router.control_plane is not None:
        try:
            control = router.control_plane.entries()
        except ControlPlaneStale:
            return error_response(503, "E_CONTROL_PLANE_UNAVAILABLE", retry_after=1.0)
        snapshot = replace(
            snapshot,
            blocked_models=snapshot.blocked_models | control.blocked_models,
            disabled_tenants=snapshot.disabled_tenants | control.disabled_tenants,
        )
    decision = decide(request, router.policy, router.catalog, snapshot)
    body = {
        "dry_run": True,
        "decision_id": None,
        "ranked": list(decision.ranked),
        "hold": decision.hold,
        "refusal": (
            {"status": decision.refusal.status, "code": decision.refusal.code}
            if decision.refusal
            else None
        ),
        **refusal_detail(decision, router),
    }
    return JSONResponse(body)


def tune_gc() -> None:
    """Keep collector pauses out of the latency tail (ADR 0019).

    The router allocates many short-lived dicts per request, almost all freed by reference
    counting. With CPython's default thresholds the cyclic collector runs constantly, and
    its pauses stall whichever request holds the interpreter: in the batch 6 load test they
    took p99 router-added latency from about 5 ms to 35 to 90 ms. Objects that live for the
    whole process are frozen out of collection, and collections run less often.
    """
    gc.collect()
    gc.freeze()
    gc.set_threshold(*GC_THRESHOLDS)


def app_from_env() -> FastAPI:
    """The runnable local gateway, configured from environment variables (batch 6).

    `router serve`, or `uvicorn --factory model_router.server:app_from_env` with one
    worker. The state store is in memory, so budgets and rate limits hold only within the
    process (ADR 0018), and the process holds a lock on its evidence file, so a second
    worker or a second gateway on the same file refuses to start (ADR 0019). See
    `local.py` for the settings.
    """
    from .local import build

    local = build()
    tune_gc()
    concurrency = int(local.settings.get("MR_MAX_CONCURRENCY", DEFAULT_MAX_CONCURRENCY))
    app = create_app(local.router, local.keys, on_shutdown=local.close,
                     max_concurrency=concurrency)  # fmt: skip
    app.state.local = local
    return app


def serve(host: str = "127.0.0.1", port: int = 8080, log_level: str = "info") -> None:
    """Run the local gateway in one process: its state store is in memory (ADR 0018)."""
    import uvicorn

    uvicorn.run(
        "model_router.server:app_from_env",
        factory=True,
        host=host,
        port=port,
        workers=1,
        log_level=log_level,
        access_log=False,
    )
