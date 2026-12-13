"""The control-plane cache: kill switch, blocked models, revoked credentials.

Framework sections 6.3 and 7.2. Tasks re-read the read-only control-plane table every
10 seconds, so a kill-switch activation takes effect within 10 seconds. If the table
cannot be read, a task keeps the last entries it read for at most
`control_plane_cache_seconds` (60 by default) and then refuses every request. An alarm
fires on the first failed refresh. Fail-open never applies here: a revocation is never
ignored because the table is unreachable (ADR 0016).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

REFRESH_S = 10.0


@dataclass(frozen=True)
class ControlEntries:
    blocked_models: frozenset[str] = frozenset()
    disabled_tenants: frozenset[str] = frozenset()
    # SHA-256 hashes of revoked API keys (keys.key_hash).
    revoked_keys: frozenset[str] = frozenset()


class ControlSource(Protocol):
    def read(self) -> ControlEntries: ...


class ControlPlaneStale(RuntimeError):
    """The last successful read is older than the cache limit, or there was none."""


@dataclass
class MemoryControlSource:
    """The table, for tests and local runs. `available` simulates it being unreachable."""

    entries: ControlEntries = field(default_factory=ControlEntries)
    available: bool = True

    def read(self) -> ControlEntries:
        if not self.available:
            raise ConnectionError("control-plane table unreachable")
        return self.entries


class ControlPlaneCache:
    """One caller refreshes at a time, outside the lock and with a time limit. Everyone
    else is served the cached entries meanwhile, so a read that hangs delays at most the
    one request doing it, by at most `read_timeout_s`, and counts as a failed refresh
    (ADR 0017, item 9)."""

    def __init__(
        self,
        source: ControlSource,
        max_age_s: float,
        timer: Callable[[], float],
        alarm: Callable[[str, str], None] = lambda name, detail: None,
        refresh_s: float = REFRESH_S,
        read_timeout_s: float = 2.0,
    ):
        self.source, self.max_age_s, self.timer = source, max_age_s, timer
        self.alarm, self.refresh_s, self.read_timeout_s = alarm, refresh_s, read_timeout_s
        self._lock = threading.Lock()
        self._entries: ControlEntries | None = None
        self._read_at: float | None = None
        self._tried_at: float | None = None
        self._refreshing = False
        self._failing = False

    def _read(self) -> ControlEntries:
        box: dict = {}

        def run():
            try:
                box["entries"] = self.source.read()
            except Exception as exc:  # reported below as a failed refresh
                box["error"] = exc

        worker = threading.Thread(target=run, daemon=True, name="control-plane-read")
        worker.start()
        worker.join(self.read_timeout_s)
        if worker.is_alive():
            raise TimeoutError("control-plane read timed out")
        if "error" in box:
            raise box["error"]
        return box["entries"]

    def entries(self) -> ControlEntries:
        """The entries in force. Raises ControlPlaneStale once they are too old to trust."""
        with self._lock:
            now = self.timer()
            due = self._tried_at is None or now - self._tried_at >= self.refresh_s
            refresh = due and not self._refreshing
            if refresh:
                self._refreshing, self._tried_at = True, now
        if refresh:
            try:
                entries = self._read()
            except Exception as exc:
                with self._lock:
                    first = not self._failing
                    self._failing, self._refreshing = True, False
                if first:
                    self.alarm("control_plane_refresh_failed", type(exc).__name__)
            else:
                with self._lock:
                    self._entries, self._read_at = entries, self.timer()
                    self._failing, self._refreshing = False, False
        with self._lock:
            if self._read_at is None or self.timer() - self._read_at > self.max_age_s:
                raise ControlPlaneStale("control-plane entries are older than the cache limit")
            return self._entries

    def age(self) -> float | None:
        """Seconds since the last successful read, for the refresh-age alarm."""
        with self._lock:
            return None if self._read_at is None else self.timer() - self._read_at
