"""The evidence path behind the commit point: buffer, flusher, lease and manifests.

Framework sections 3.4 and 6.3, reference implementations for the AWS path that batch 5
builds. The buffer stands in for the task's synced append on EFS, the object store for
the S3 evidence bucket under Object Lock, and the lease table for a DynamoDB item
written with conditional updates. Each keeps the contract its AWS counterpart must meet:

- A record is committed once its append to the buffer is synced. Nothing is dispatched
  before that (P5).
- When the object store is down the buffer grows, up to its capacity, and then refuses,
  so requests fail with 503 rather than run without durable evidence.
- When the buffer is unavailable every request is refused.
- One task owns a buffer at a time, by lease. Every lease carries a fencing token that
  only grows. The buffer and the object store reject writes with an older token, so a
  task that lost its lease (killed, paused or partitioned) can neither append nor
  flush. The new owner flushes the buffered records under the original chain, so the
  chain has no gap and no fork (ADR 0016).
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .evidence import GENESIS, canonical
from .sinks import SinkError

# ------------------------------------------------------------------ errors


class StoreUnavailable(RuntimeError):
    """The object store could not be reached. Flushing waits and the buffer grows."""


class ObjectLocked(RuntimeError):
    """The key already exists. Objects are write-once, as under S3 Object Lock."""


class Fenced(RuntimeError):
    """The writer's fencing token is older than the latest one issued for this buffer."""


# ------------------------------------------------------------------ lease table


@dataclass
class Lease:
    owner: str
    token: int
    expires_at: float


class LeaseTable:
    """Leases with fencing tokens. Acquisition is atomic, as a conditional write is."""

    def __init__(self):
        self._lock = threading.Lock()
        self._leases: dict[str, Lease] = {}
        self._tokens: dict[str, int] = {}

    def acquire(self, buffer_id: str, owner: str, now: float, ttl_s: float) -> int | None:
        """A new token if the lease is free or expired, else None. A token is never reused."""
        with self._lock:
            lease = self._leases.get(buffer_id)
            if lease is not None and lease.expires_at > now and lease.owner != owner:
                return None
            token = self._tokens.get(buffer_id, 0) + 1
            self._tokens[buffer_id] = token
            self._leases[buffer_id] = Lease(owner, token, now + ttl_s)
            return token

    def renew(self, buffer_id: str, owner: str, token: int, now: float, ttl_s: float) -> bool:
        with self._lock:
            lease = self._leases.get(buffer_id)
            if lease is None or lease.token != token or lease.owner != owner:
                return False
            if lease.expires_at <= now:
                return False  # once expired, a lease is re-acquired, never revived
            lease.expires_at = now + ttl_s
            return True

    def current(self, buffer_id: str) -> int:
        """The latest token issued for this buffer, the fence every write is checked against."""
        with self._lock:
            return self._tokens.get(buffer_id, 0)


# ------------------------------------------------------------------ object store


class MemoryObjectStore:
    """Write-once objects with per-buffer fencing, and a switch to simulate an outage."""

    def __init__(self):
        self._lock = threading.Lock()
        self.objects: dict[str, bytes] = {}
        self._fence: dict[str, int] = {}
        self.available = True

    def put(self, key: str, data: bytes, buffer_id: str, token: int) -> None:
        with self._lock:
            if not self.available:
                raise StoreUnavailable("object store unavailable")
            if token < self._fence.get(buffer_id, 0):
                raise Fenced(f"token {token} is older than {self._fence[buffer_id]}")
            if key in self.objects:
                raise ObjectLocked(key)
            self._fence[buffer_id] = token
            self.objects[key] = data

    def records(self, prefix: str = "chains/") -> list[dict]:
        """Every record under a prefix, for verification."""
        with self._lock:
            out = []
            for key in sorted(self.objects):
                if key.startswith(prefix):
                    out.extend(json.loads(line) for line in self.objects[key].splitlines() if line)
            return out

    def manifests(self) -> list[dict]:
        with self._lock:
            return [
                json.loads(self.objects[k])
                for k in sorted(self.objects)
                if k.startswith("manifests/")
            ]


# ------------------------------------------------------------------ buffer


class EvidenceBuffer:
    """One writer's buffered records on a shared file system (the EFS stand-in).

    Records are appended as canonical JSON lines and synced. A separate file holds how
    many have been flushed. `available` simulates the file system being unreachable.
    """

    def __init__(self, directory: str | Path, writer_id: str, capacity: int, leases: LeaseTable):
        self.directory = Path(directory)
        self.writer_id = writer_id
        self.capacity = capacity
        self.leases = leases
        self.available = True
        self._lock = threading.Lock()

    @property
    def buffer_id(self) -> str:
        return self.writer_id

    @property
    def _log(self) -> Path:
        return self.directory / f"{self.writer_id}.jsonl"

    @property
    def _mark(self) -> Path:
        return self.directory / f"{self.writer_id}.flushed"

    def _check(self) -> None:
        if not self.available or not self.directory.is_dir():
            raise SinkError("evidence buffer unavailable")

    def _all(self) -> list[dict]:
        if not self._log.exists():
            return []
        lines = self._log.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line]

    def flushed_count(self) -> int:
        return int(self._mark.read_text()) if self._mark.exists() else 0

    def pending(self) -> list[dict]:
        with self._lock:
            self._check()
            return self._all()[self.flushed_count() :]

    def append(self, record: dict, token: int) -> None:
        """The commit point. Raises SinkError if the record is not durable."""
        with self._lock:
            self._check()
            if token != self.leases.current(self.buffer_id):
                raise SinkError("buffer lease lost: this task may no longer write")
            if len(self._all()) - self.flushed_count() >= self.capacity:
                raise SinkError("evidence buffer full")
            try:
                with self._log.open("ab") as fh:
                    start = fh.tell()
                    try:
                        fh.write(canonical(record) + b"\n")
                        fh.flush()
                        os.fsync(fh.fileno())
                    except OSError:
                        fh.truncate(start)
                        raise
            except OSError as exc:
                raise SinkError(str(exc)) from exc

    def mark_flushed(self, count: int, token: int) -> None:
        with self._lock:
            self._check()
            if token != self.leases.current(self.buffer_id):
                raise Fenced("buffer lease lost")
            tmp = self._mark.with_suffix(".tmp")
            tmp.write_text(str(self.flushed_count() + count))
            os.replace(tmp, self._mark)

    def last_record(self) -> dict | None:
        with self._lock:
            self._check()
            records = self._all()
            return records[-1] if records else None


class BufferSink:
    """The sink an EvidenceLog writes through: the buffer, under this task's lease."""

    def __init__(self, buffer: EvidenceBuffer, token: Callable[[], int]):
        self.buffer, self.token = buffer, token

    def append(self, record: dict) -> None:
        self.buffer.append(record, self.token())


# ------------------------------------------------------------------ flusher


class Flusher:
    """Copies buffered records to the object store in batches, one epoch per object, and
    publishes chain-head manifests. Run by whichever task holds the buffer's lease."""

    def __init__(self, buffer: EvidenceBuffer, store: MemoryObjectStore, batch_size: int = 500):
        self.buffer, self.store, self.batch_size = buffer, store, batch_size

    def flush(self, token: int) -> int:
        """Flush what is pending. Returns how many records moved. On StoreUnavailable the
        records stay buffered, and the next flush picks them up."""
        moved = 0
        while True:
            pending = self.buffer.pending()
            if not pending:
                return moved
            epoch = pending[0]["chain_epoch"]
            batch = []
            for record in pending[: self.batch_size]:
                if record["chain_epoch"] != epoch:
                    break  # one epoch per object
                batch.append(record)
            first, last = batch[0]["sequence"], batch[-1]["sequence"]
            key = f"chains/{self.buffer.writer_id}/{epoch:06d}/{first:012d}-{last:012d}.jsonl"
            data = b"".join(canonical(r) + b"\n" for r in batch)
            # If the object exists, it was flushed before the mark was written last time.
            with contextlib.suppress(ObjectLocked):
                self.store.put(key, data, self.buffer.buffer_id, token)
            self.buffer.mark_flushed(len(batch), token)
            moved += len(batch)

    def publish_manifest(self, token: int, timestamp: str) -> dict | None:
        """Anchor the chain head of the last flushed record under Object Lock."""
        record = self.buffer.last_record()
        if record is None or self.buffer.pending():
            return None  # anchor only what is already in the store
        manifest = {
            "writer_id": record["writer_id"],
            "chain_epoch": record["chain_epoch"],
            "last_sequence": record["sequence"],
            "head_sha256": record["record_sha256"],
            "timestamp": timestamp,
        }
        key = (
            f"manifests/{record['writer_id']}/{record['chain_epoch']:06d}/"
            f"{record['sequence']:012d}.json"
        )
        # If the object exists, this head is already anchored.
        with contextlib.suppress(ObjectLocked):
            self.store.put(key, json.dumps(manifest).encode(), self.buffer.buffer_id, token)
        return manifest


def resume_head(buffer: EvidenceBuffer) -> tuple[int, int, str]:
    """(epoch, next sequence, head hash) to continue a chain from its buffer."""
    last = buffer.last_record()
    if last is None:
        return 1, 0, GENESIS
    return last["chain_epoch"], last["sequence"] + 1, last["record_sha256"]
