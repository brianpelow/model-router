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
        self.append_many([record])

    def append_many(self, records: list[dict]) -> None:
        """Append records with one write and one fsync. All are committed, or none are."""
        if self.poisoned:
            raise SinkError("evidence file holds an uncommitted record; writer must roll epoch")
        try:
            with self.path.open("ab") as fh:
                start = fh.tell()
                try:
                    fh.write(b"".join(canonical(r) + b"\n" for r in records))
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


class _Pending:
    __slots__ = ("record", "sealed", "error", "done")

    def __init__(self, record: dict):
        self.record, self.sealed, self.error, self.done = record, None, None, False


class EvidenceLog:
    """Seals records into the chain and commits them. The head moves only on success.

    Commits are grouped (ADR 0020). A record that arrives while a commit is in progress
    waits, and the next commit takes every waiting record: it seals them in arrival order
    and writes them with one synced append. Each `write` still returns only after its own
    record is durable, so P5 holds, and the chain order is the order records arrived. A
    failed commit fails every record in it and leaves the head where it was. A sink that
    has only `append` is committed one record at a time, as before.
    """

    def __init__(self, writer: ChainWriter, sink):
        self.writer = writer
        self.sink = sink
        self._cond = threading.Condition()
        self._queue: list[_Pending] = []
        self._committing = False

    def write(self, record: dict) -> dict:
        entry = _Pending(record)
        with self._cond:
            self._queue.append(entry)
            while not entry.done and self._committing:
                self._cond.wait()
            if entry.done:
                return self._result(entry)
            self._committing = True
            batch, self._queue = self._queue, []
        try:
            self._commit(batch)
        finally:
            with self._cond:
                self._committing = False
                self._cond.notify_all()
        return self._result(entry)

    @staticmethod
    def _result(entry: _Pending) -> dict:
        if entry.error is not None:
            raise entry.error
        if entry.sealed is None:  # never returns success without a durable record (P5)
            raise SinkError("record was not committed")
        return entry.sealed

    def _commit(self, batch: list[_Pending]) -> None:
        saved = (self.writer.chain_epoch, self.writer.sequence, self.writer.head)
        try:
            if _batches(self.sink):
                self._commit_many(batch, saved)
            else:
                for entry in batch:
                    self._commit_one(entry)
        except BaseException as exc:
            # Something outside the sink call failed, for example the committing thread
            # was interrupted. Every record not yet settled fails, and if the batch path
            # was mid-way the head goes back to where it was, so no later record is
            # sealed against a record that was never written.
            undone = [e for e in batch if not e.done]
            if undone and _batches(self.sink) and not any(e.sealed for e in batch):
                self.writer.chain_epoch, self.writer.sequence, self.writer.head = saved
            error = SinkError(f"commit failed: {type(exc).__name__}")
            for entry in undone:
                entry.error, entry.done = error, True
            raise

    def _commit_many(self, batch: list[_Pending], saved: tuple) -> None:
        sealed, members = [], []
        for entry in batch:
            try:
                record = self.writer.seal(entry.record)
            except Exception as exc:
                # A record that cannot be sealed fails for its own writer only. The rest
                # are sealed against the head as it stands, so the chain has no gap.
                entry.error = exc
                entry.done = True
                continue
            self.writer.advance(record)  # provisional until the append succeeds
            sealed.append(record)
            members.append(entry)
        if not sealed:
            return
        try:
            self.sink.append_many(sealed)
        except Exception as exc:  # any sink failure means no record in the batch is durable
            self.writer.chain_epoch, self.writer.sequence, self.writer.head = saved
            error = exc if isinstance(exc, SinkError) else SinkError(str(exc))
            for entry in members:
                entry.error, entry.done = error, True
            return
        for entry, record in zip(members, sealed, strict=True):
            entry.sealed, entry.done = record, True

    def _commit_one(self, entry: _Pending) -> None:
        try:
            record = self.writer.seal(entry.record)
        except Exception as exc:  # fails for its own writer, as a single write always did
            entry.error = exc
            entry.done = True
            return
        try:
            self.sink.append(record)
        except Exception as exc:  # any sink failure means the record is not durable
            entry.error = exc if isinstance(exc, SinkError) else SinkError(str(exc))
        else:
            self.writer.advance(record)
            entry.sealed = record
        entry.done = True


def _batches(sink) -> bool:
    """Does this sink commit a batch with `append_many`? Only if no subclass overrides
    `append` below the class that defines `append_many`, so a sink that customizes
    single appends is never bypassed."""
    mro = type(sink).__mro__
    many = next((i for i, c in enumerate(mro) if "append_many" in c.__dict__), None)
    one = next((i for i, c in enumerate(mro) if "append" in c.__dict__), None)
    return many is not None and (one is None or many <= one)
