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
import fcntl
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
    """Write-once objects with per-buffer fencing, and a switch to simulate an outage.

    A buffer's objects live only under `chains/<buffer_id>/` and `manifests/<buffer_id>/`,
    so one writer cannot create another's keys. The fence for a buffer is raised when a
    new lease owner claims it, before that owner writes anything, so a stale token is
    refused even if the old owner reaches the store first (ADR 0017, item 4).
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.objects: dict[str, bytes] = {}
        self._fence: dict[str, int] = {}
        self.available = True

    def fence(self, buffer_id: str, token: int) -> None:
        with self._lock:
            if not self.available:
                raise StoreUnavailable("object store unavailable")
            self._fence[buffer_id] = max(self._fence.get(buffer_id, 0), token)

    def put(self, key: str, data: bytes, buffer_id: str, token: int) -> None:
        with self._lock:
            if not self.available:
                raise StoreUnavailable("object store unavailable")
            if not (
                key.startswith(f"chains/{buffer_id}/") or key.startswith(f"manifests/{buffer_id}/")
            ):
                raise Fenced(f"{key} is outside {buffer_id}'s prefixes")
            if token < self._fence.get(buffer_id, 0):
                raise Fenced(f"token {token} is older than {self._fence[buffer_id]}")
            if key in self.objects:
                raise ObjectLocked(key)
            self._fence[buffer_id] = max(self._fence.get(buffer_id, 0), token)
            self.objects[key] = data

    def get(self, key: str) -> bytes:
        with self._lock:
            if not self.available:
                raise StoreUnavailable("object store unavailable")
            return self.objects[key]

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


class IntegrityError(RuntimeError):
    """The store holds an object for these sequences whose records differ from the buffer."""


class EvidenceBuffer:
    """One writer's buffered records on a shared file system (the EFS stand-in).

    Records are appended as canonical JSON lines and synced. Two small files sit beside
    them: the owner file holds the fencing token of the task that claimed the buffer,
    and the mark file holds how many records have been flushed. Every write takes an
    exclusive flock on a lock file (Linux maps flock to NFS byte-range locks, which
    EFS honors, and flock excludes other open files in the same process too), then
    checks the owner file, then writes and syncs. The check and the write are therefore
    one step for every task on every host, and a task that lost its lease cannot append
    even if it passed a check a moment earlier (ADR 0017, item 2).
    """

    def __init__(self, directory: str | Path, writer_id: str, capacity: int, leases: LeaseTable):
        self.directory = Path(directory)
        self.writer_id = writer_id
        self.capacity = capacity
        self.leases = leases
        self.available = True
        self.poisoned = False
        self._lock = threading.Lock()
        # Decisions that will dispatch reserve room for their outcome (ADR 0017, item 8).
        self._outcome_slots = 0

    @property
    def buffer_id(self) -> str:
        return self.writer_id

    def _path(self, suffix: str) -> Path:
        return self.directory / f"{self.writer_id}.{suffix}"

    @contextlib.contextmanager
    def _exclusive(self):
        """Thread lock plus an exclusive record lock on the lock file, held throughout."""
        with self._lock:
            if not self.available or not self.directory.is_dir():
                raise SinkError("evidence buffer unavailable")
            try:
                fh = open(self._path("lock"), "a+b")  # noqa: SIM115 - held across the block
            except OSError as exc:
                raise SinkError(str(exc)) from exc
            try:
                fcntl.flock(fh, fcntl.LOCK_EX)
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fh, fcntl.LOCK_UN)
                fh.close()

    def _owner(self) -> int:
        path = self._path("owner")
        return int(path.read_text()) if path.exists() else 0

    def _write_small(self, suffix: str, value: str) -> None:
        tmp = self._path(suffix + ".tmp")
        with tmp.open("w") as fh:
            fh.write(value)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._path(suffix))

    def _all(self) -> list[dict]:
        path = self._path("jsonl")
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line]

    def flushed_count(self) -> int:
        path = self._path("flushed")
        return int(path.read_text()) if path.exists() else 0

    def claim(self, token: int) -> None:
        """Take the buffer for a new lease token. From now on only this token writes here."""
        with self._exclusive():
            if token <= self._owner():
                raise Fenced(f"token {token} is not newer than {self._owner()}")
            self._write_small("owner", str(token))
            self._outcome_slots = 0

    def pending(self) -> list[dict]:
        with self._exclusive():
            return self._all()[self.flushed_count() :]

    def last_record(self) -> dict | None:
        with self._exclusive():
            records = self._all()
            return records[-1] if records else None

    def append(self, record: dict, token: int) -> None:
        """The commit point. Raises SinkError if the record is not durable."""
        with self._exclusive():
            if self.poisoned:
                raise SinkError("evidence buffer holds an uncommitted record")
            if token != self._owner():
                raise SinkError("buffer lease lost: this task may no longer write")
            used = len(self._all()) - self.flushed_count()
            is_outcome = record.get("record_type") == "outcome"
            dispatches = record.get("record_type") == "decision" and (
                record.get("refusal") is None or record.get("observe_dispatch")
            )
            if is_outcome and self._outcome_slots > 0:
                needed = 1  # its room was reserved with its decision
            else:
                needed = 2 if dispatches else 1
                if used + self._outcome_slots + needed > self.capacity:
                    raise SinkError("evidence buffer full")
            path = self._path("jsonl")
            try:
                with path.open("ab") as fh:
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
                            # The uncommitted record may still be there. Refuse every later
                            # append rather than reuse its sequence (ADR 0017, item 6).
                            self.poisoned = True
                        raise
            except OSError as exc:
                raise SinkError(str(exc)) from exc
            if is_outcome and self._outcome_slots > 0:
                self._outcome_slots -= 1
            elif dispatches:
                self._outcome_slots += 1

    def mark_flushed(self, upto: int, expected: int, token: int) -> None:
        """Set the flushed count to `upto`, only if it is still `expected` and this token
        owns the buffer. An absolute, compare-and-set mark cannot be advanced twice."""
        with self._exclusive():
            if token != self._owner():
                raise Fenced("buffer lease lost")
            current = self.flushed_count()
            if current != expected:
                raise Fenced(f"flushed count is {current}, expected {expected}")
            self._write_small("flushed", str(upto))


class BufferSink:
    """The sink an EvidenceLog writes through: the buffer, under this task's lease."""

    def __init__(self, buffer: EvidenceBuffer, token: Callable[[], int]):
        self.buffer, self.token = buffer, token

    def append(self, record: dict) -> None:
        self.buffer.append(record, self.token())


def take_over(buffer: EvidenceBuffer, store: MemoryObjectStore, token: int) -> None:
    """What a new lease owner does before anything else: claim the buffer, then raise the
    store's fence, so neither will accept the previous owner's token again."""
    buffer.claim(token)
    store.fence(buffer.buffer_id, token)


# ------------------------------------------------------------------ flusher


class Flusher:
    """Copies buffered records to the object store in batches, one epoch per object, and
    publishes chain-head manifests. Run by whichever task holds the buffer's lease.

    Objects are keyed by their first sequence only. After a crash between a put and its
    mark, the restart finds the object already there, checks its records against the
    buffer and advances the mark by the object's own count, however many records were
    appended since (ADR 0017, item 1).
    """

    def __init__(self, buffer: EvidenceBuffer, store: MemoryObjectStore, batch_size: int = 500):
        self.buffer, self.store, self.batch_size = buffer, store, batch_size
        self._lock = threading.Lock()

    def flush(self, token: int) -> int:
        """Flush what is pending. Returns how many records moved. On StoreUnavailable the
        records stay buffered, and the next flush picks them up."""
        with self._lock:
            moved = 0
            while True:
                done = self.buffer.flushed_count()
                pending = self.buffer.pending()
                if not pending:
                    return moved
                epoch, first = pending[0]["chain_epoch"], pending[0]["sequence"]
                key = f"chains/{self.buffer.writer_id}/{epoch:06d}/{first:012d}.jsonl"
                batch = []
                for record in pending[: self.batch_size]:
                    if record["chain_epoch"] != epoch:
                        break  # one epoch per object
                    batch.append(record)
                try:
                    self.store.put(key, b"".join(canonical(r) + b"\n" for r in batch),
                                   self.buffer.buffer_id, token)  # fmt: skip
                except ObjectLocked:
                    stored = [json.loads(x) for x in self.store.get(key).splitlines() if x]
                    ours = [r["record_sha256"] for r in pending[: len(stored)]]
                    if [r.get("record_sha256") for r in stored] != ours:
                        raise IntegrityError(f"{key} holds different records") from None
                    batch = stored
                self.buffer.mark_flushed(done + len(batch), done, token)
                moved += len(batch)

    def publish_manifest(self, token: int, timestamp: str) -> dict | None:
        """Anchor the chain head of the last flushed record under Object Lock."""
        with self._lock:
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
