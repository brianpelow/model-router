"""Exports telemetry off the request path (framework sections 5.2 and 6.5).

Each request encodes its own spans and metric points as it finishes, after its outcome is
recorded and after its router-added latency has ended, and puts them on a bounded queue.
Encoding there spreads the work evenly across requests. Encoding a whole batch at once on
the export thread held the interpreter lock long enough to add tens of milliseconds to
other requests' p99 (ADR 0019). A background thread joins the encoded spans into OTLP/JSON
and sends them to a file or an OTLP/HTTP collector. When the queue is full, telemetry is
dropped, never waited for: the router's own latency objective outranks a complete trace
(ADR 0018). Dropped and failed exports raise the `telemetry_lost` alarm, at most once a
minute. Uses only the standard library.
"""

from __future__ import annotations

import contextlib
import json
import queue
import threading
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

from .telemetry import RequestTelemetry, metric_points, metrics_payload, spans_for, wrap_spans

TRACES, METRICS = "/v1/traces", "/v1/metrics"
Sender = Callable[[str, str], None]


class FileSender:
    """Appends each export as one JSON line to `traces.jsonl` or `metrics.jsonl`."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def __call__(self, path: str, body: str) -> None:
        name = "traces.jsonl" if path == TRACES else "metrics.jsonl"
        with (self.directory / name).open("a", encoding="utf-8") as fh:
            fh.write(body + "\n")


class OtlpHttpSender:
    """Posts OTLP/JSON to a collector, for example `http://collector:4318`."""

    def __init__(self, endpoint: str, timeout_s: float = 5.0):
        self.endpoint = endpoint.rstrip("/")
        self.timeout_s = timeout_s

    def __call__(self, path: str, body: str) -> None:
        request = urllib.request.Request(
            self.endpoint + path,
            data=body.encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
            response.read()


class TelemetryExporter:
    """A bounded queue and a batching thread. Call it with each request's telemetry."""

    def __init__(
        self,
        send: Sender,
        interval_s: float = 1.0,
        max_queue: int = 10_000,
        batch_size: int = 512,
        service: str = "model-router",
        on_error: Callable[[Exception], None] = lambda exc: None,
        alarm: Callable[[str, str], None] = lambda name, detail: None,
        alarm_interval_s: float = 60.0,
        timer: Callable[[], float] = time.monotonic,
    ):
        self._send, self._interval, self._batch = send, interval_s, batch_size
        self._service, self._on_error = service, on_error
        self._alarm, self._alarm_interval, self._timer = alarm, alarm_interval_s, timer
        self._queue: queue.Queue[tuple[str, list]] = queue.Queue(maxsize=max_queue)
        self.dropped = 0
        self.failed = 0
        self._last_alarm: float | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._count_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        prefix, _, suffix = json.dumps(wrap_spans([], service), separators=(",", ":")).partition(
            '"spans":[]'
        )
        self._wrap = (prefix + '"spans":[', "]" + suffix)

    def __call__(self, item: RequestTelemetry) -> None:
        """Encode one request's telemetry and queue it. Never blocks and never raises."""
        try:
            spans = ",".join(json.dumps(s, separators=(",", ":")) for s in spans_for(item))
            encoded = (spans, metric_points(item))
        except Exception as exc:
            self._lost("failed", exc)
            return
        try:
            self._queue.put_nowait(encoded)
        except queue.Full:
            self._lost("dropped")

    def _lost(self, kind: str, exc: Exception | None = None) -> None:
        with self._count_lock:
            if kind == "dropped":
                self.dropped += 1
            else:
                self.failed += 1
            now = self._timer()
            due = self._last_alarm is None or now - self._last_alarm >= self._alarm_interval
            if due:
                self._last_alarm = now
            detail = f"dropped={self.dropped} failed={self.failed}"
        if exc is not None:
            with contextlib.suppress(Exception):
                self._on_error(exc)
        if due:
            # Rate-limited, so a collector outage raises one alarm a minute, not one per
            # request (section 6.5).
            with contextlib.suppress(Exception):
                self._alarm("telemetry_lost", detail)

    def start(self) -> TelemetryExporter:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="telemetry", daemon=True)
            self._thread.start()
        return self

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            self.flush()
        self.flush()

    def flush(self) -> int:
        """Send everything queued. Returns how many requests were exported."""
        with self._lock:
            items: list[tuple[str, list]] = []
            while True:
                try:
                    items.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            for i in range(0, len(items), self._batch):
                self._export(items[i : i + self._batch])
            return len(items)

    def _export(self, items: list[tuple[str, list]]) -> None:
        now = time.time_ns()
        spans = ",".join(s for s, _ in items if s)
        points = [p for _, ps in items for p in ps]
        payloads = [(TRACES, self._wrap[0] + spans + self._wrap[1])]
        if points:
            start = now - int(self._interval * 1e9)
            metrics = metrics_payload(points, start, now, self._service)
            payloads.append((METRICS, json.dumps(metrics, separators=(",", ":"))))
        for path, body in payloads:
            try:
                self._send(path, body)
            except Exception as exc:  # an export failure never reaches a request
                self._lost("failed", exc)

    def shutdown(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 5)
