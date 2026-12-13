"""Exports telemetry off the request path (framework sections 5.2 and 6.5).

Requests hand their telemetry to a bounded queue and return. A background thread batches
the queue into OTLP/JSON and sends it to a file or to an OTLP/HTTP collector. When the
queue is full, telemetry is dropped and counted, never waited for: the router's own
latency objective outranks a complete trace (ADR 0018). Uses only the standard library.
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

from .telemetry import RequestTelemetry, metric_points, metrics_payload, resource_spans

TRACES, METRICS = "/v1/traces", "/v1/metrics"
Sender = Callable[[str, dict], None]


class FileSender:
    """Appends each export as one JSON line to `traces.jsonl` or `metrics.jsonl`."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def __call__(self, path: str, payload: dict) -> None:
        name = "traces.jsonl" if path == TRACES else "metrics.jsonl"
        with (self.directory / name).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, separators=(",", ":")) + "\n")


class OtlpHttpSender:
    """Posts OTLP/JSON to a collector, for example `http://collector:4318`."""

    def __init__(self, endpoint: str, timeout_s: float = 5.0):
        self.endpoint = endpoint.rstrip("/")
        self.timeout_s = timeout_s

    def __call__(self, path: str, payload: dict) -> None:
        request = urllib.request.Request(
            self.endpoint + path,
            data=json.dumps(payload).encode("utf-8"),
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
        interval_s: float = 5.0,
        max_queue: int = 10_000,
        batch_size: int = 512,
        service: str = "model-router",
        on_error: Callable[[Exception], None] = lambda exc: None,
    ):
        self._send, self._interval, self._batch = send, interval_s, batch_size
        self._service, self._on_error = service, on_error
        self._queue: queue.Queue[RequestTelemetry] = queue.Queue(maxsize=max_queue)
        self.dropped = 0
        self.failed = 0
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def __call__(self, item: RequestTelemetry) -> None:
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            self.dropped += 1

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
            items: list[RequestTelemetry] = []
            while True:
                try:
                    items.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            for i in range(0, len(items), self._batch):
                self._export(items[i : i + self._batch])
            return len(items)

    def _export(self, items: list[RequestTelemetry]) -> None:
        now = time.time_ns()
        start = min(int(t.started_at.timestamp() * 1e9) for t in items)
        points = [p for t in items for p in metric_points(t)]
        payloads = [(TRACES, resource_spans(items, self._service))]
        if points:
            payloads.append((METRICS, metrics_payload(points, start, now, self._service)))
        for path, payload in payloads:
            try:
                self._send(path, payload)
            except Exception as exc:  # an export failure never reaches a request
                self.failed += 1
                with contextlib.suppress(Exception):
                    self._on_error(exc)

    def shutdown(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 5)
