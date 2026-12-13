"""Durable evidence sinks and the evidence log.

Framework section 3.4 and P5. A record is committed when the sink's append returns.
FileSink appends one canonical JSON line and fsyncs, the local analogue of the synced
EFS append. The S3 flusher and manifests arrive with the AWS deployment in batch 5.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

from .evidence import ChainWriter, canonical


class SinkError(RuntimeError):
    """The record could not be made durable. Nothing may be dispatched on its behalf."""


class MemorySink:
    def __init__(self):
        self.records: list[dict] = []

    def append(self, record: dict) -> None:
        self.records.append(record)


class FailingSink:
    """A sink that always fails, for proving dispatch is blocked (P5)."""

    def append(self, record: dict) -> None:
        raise SinkError("evidence store unavailable")


class FileSink:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def append(self, record: dict) -> None:
        try:
            with self.path.open("ab") as fh:
                fh.write(canonical(record) + b"\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError as exc:
            raise SinkError(str(exc)) from exc


class EvidenceLog:
    """Seals records into the chain and commits them. The head moves only on success."""

    def __init__(self, writer: ChainWriter, sink):
        self.writer = writer
        self.sink = sink
        self._lock = threading.Lock()

    def write(self, record: dict) -> dict:
        with self._lock:
            sealed = self.writer.seal(record)
            try:
                self.sink.append(sealed)
            except SinkError:
                raise
            except Exception as exc:  # any sink failure means the record is not durable
                raise SinkError(str(exc)) from exc
            self.writer.advance(sealed)
            return sealed
