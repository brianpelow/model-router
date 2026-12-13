"""Tenant API keys and attester credentials (framework section 7.3). Pure.

Keys carry a fixed prefix so secret scanners can find a leaked one. Only a SHA-256 hash
is stored: a key is 32 random bytes, so a slow hash adds nothing. Every key expires,
90 days by default, and a tenant may hold at most two live keys so it can rotate without
downtime. An attester credential is a separate key bound to an attester id that the
policy names on attested attributes.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

PREFIX = "mr_"
ATTESTER_PREFIX = "mra_"
DEFAULT_LIFETIME = timedelta(days=90)
MAX_LIVE_KEYS = 2


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Credential:
    kind: str  # "tenant" or "attester"
    principal: str  # tenant id or attester id
    expires_at: datetime


class KeyLimitError(ValueError):
    """The tenant already holds two live keys. Revoke one before issuing another."""


class KeyStore:
    def __init__(self):
        self._lock = threading.Lock()
        self._keys: dict[str, Credential] = {}

    def issue(
        self,
        kind: str,
        principal: str,
        now: datetime,
        lifetime: timedelta = DEFAULT_LIFETIME,
    ) -> str:
        """Create a key and return it. This is the only time the plaintext exists here."""
        if kind not in ("tenant", "attester"):
            raise ValueError(f"unknown credential kind {kind!r}")
        if lifetime <= timedelta(0) or lifetime > DEFAULT_LIFETIME:
            raise ValueError("a key must expire within 90 days")
        with self._lock:
            live = [
                c
                for c in self._keys.values()
                if c.kind == kind and c.principal == principal and c.expires_at > now
            ]
            if len(live) >= MAX_LIVE_KEYS:
                raise KeyLimitError(f"{principal} already holds {MAX_LIVE_KEYS} live keys")
            key = (PREFIX if kind == "tenant" else ATTESTER_PREFIX) + secrets.token_urlsafe(32)
            self._keys[key_hash(key)] = Credential(kind, principal, now + lifetime)
            return key

    def add_hash(self, digest: str, credential: Credential) -> None:
        """Load a stored key hash, as a deployment does at start-up."""
        with self._lock:
            self._keys[digest] = credential

    def revoke(self, key: str) -> None:
        with self._lock:
            self._keys.pop(key_hash(key), None)

    def resolve(self, key: str | None, kind: str, now: datetime) -> str | None:
        """The principal a live key of this kind belongs to, or None."""
        if not key:
            return None
        with self._lock:
            credential = self._keys.get(key_hash(key))
        if credential is None or credential.kind != kind or credential.expires_at <= now:
            return None
        return credential.principal
