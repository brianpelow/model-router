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
    """Appends a canonical JSON line and fsyncs.

    A failed append is rolled back to the file's previous length, so a record that was
    never committed cannot remain in the file and its sequence number can be reused. If the
    rollback itself fails, the sink refuses every later append, which fails closed rather
    than leaving an uncommitted record in the chain (ADR 0013, item 3).
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.poisoned = False

    def append(self, record: dict) -> None:
        if self.poisoned:
            raise SinkError("evidence file holds an uncommitted record; writer must roll epoch")
        try:
            with self.path.open("ab") as fh:
                start = fh.tell()
                try:
                    fh.write(canonical(record) + b"\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                except OSError:
                    try:
                        fh.truncate(start)
                        os.fsync(fh.fileno())
                    except OSError:
                        self.poisoned = True
                    raise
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
