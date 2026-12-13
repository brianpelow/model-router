"""Runtime state: budgets, reservations, breakers, session pins and the kill switch.

Framework sections 4.2 and 4.3. InMemoryStateStore is the reference implementation
and the test double. Batch 5 adds a DynamoDB store with the same interface, using
conditional writes where this one uses a lock.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from datetime import UTC, datetime

from .model import Downgrade, Policy, SessionPin, Snapshot, Tenant


def period_key(period: str, now: datetime) -> str:
    day = now.astimezone(UTC).date()
    return day.isoformat() if period == "day" else day.strftime("%Y-%m")


@dataclass
class Hold:
    reservation_id: str
    tenant: str
    amount: float
    periods: tuple[tuple[str, str], ...]
    overage: bool
    expires_at: datetime
    first_model: str
    decision_id: str


class InMemoryStateStore:
    """Thread-safe state with atomic reservation. A hold either fits every budget or fails."""

    def __init__(self, policy: Policy):
        self._policy = policy
        self._lock = threading.Lock()
        self._spent: dict[tuple[str, str, str], float] = {}
        self._overage_spent: dict[tuple[str, str, str], float] = {}
        self._holds: dict[str, Hold] = {}
        self._pins: dict[tuple[str, str], SessionPin] = {}
        self.breakers_open: set[str] = set()
        self.blocked_models: set[str] = set()
        self.disabled_tenants: set[str] = set()

    # ------------------------------------------------------------ budgets

    def _held(self, tenant: str, period: str, key: str, overage: bool) -> float:
        return sum(
            h.amount
            for h in self._holds.values()
            if h.tenant == tenant and h.overage == overage and (period, key) in h.periods
        )

    def _remaining(self, tenant: Tenant, now: datetime):
        """(budget_remaining, downgrade) with the binding budget's downgrade if it has one."""
        best = (math.inf, None)
        for b in tenant.budgets:
            key = period_key(b.period, now)
            left = b.limit - self._spent.get((tenant.id, b.period, key), 0.0)
            left -= self._held(tenant.id, b.period, key, overage=False)
            downgrade = None
            if b.on_exhaust == "downgrade" and b.downgrade_rule and b.overage_limit is not None:
                over = b.overage_limit - self._overage_spent.get((tenant.id, b.period, key), 0.0)
                over -= self._held(tenant.id, b.period, key, overage=True)
                downgrade = Downgrade(b.downgrade_rule, max(over, 0.0))
            if left < best[0]:
                best = (left, downgrade)
        remaining, downgrade = best
        return max(remaining, 0.0), downgrade

    def snapshot(self, tenant_id: str, session: str | None, now: datetime) -> Snapshot:
        with self._lock:
            tenant = self._policy.tenants.get(tenant_id)
            remaining, downgrade = self._remaining(tenant, now) if tenant else (0.0, None)
            pin = self._pins.get((tenant_id, session)) if session else None
            return Snapshot(
                clock=now,
                budget_remaining=remaining,
                breakers_open=frozenset(self.breakers_open),
                session_pin=pin,
                blocked_models=frozenset(self.blocked_models),
                disabled_tenants=frozenset(self.disabled_tenants),
                downgrade=downgrade,
            )

    def reserve(
        self,
        tenant_id: str,
        amount: float,
        reservation_id: str,
        now: datetime,
        expires_at: datetime,
        overage: bool,
        first_model: str,
        decision_id: str,
    ) -> bool:
        """Atomically place a hold if it fits. The in-memory analogue of a conditional write."""
        with self._lock:
            tenant = self._policy.tenants[tenant_id]
            remaining, downgrade = self._remaining(tenant, now)
            limit = downgrade.overage_remaining if overage and downgrade else remaining
            if amount > limit:
                return False
            periods = tuple((b.period, period_key(b.period, now)) for b in tenant.budgets)
            self._holds[reservation_id] = Hold(
                reservation_id,
                tenant_id,
                amount,
                periods,
                overage,
                expires_at,
                first_model,
                decision_id,
            )
            return True

    def settle(self, reservation_id: str, actual: float) -> float:
        """Convert a hold to actual spend. Returns the amount released."""
        with self._lock:
            hold = self._holds.pop(reservation_id)
            ledger = self._overage_spent if hold.overage else self._spent
            for period, key in hold.periods:
                ledger[(hold.tenant, period, key)] = ledger.get((hold.tenant, period, key), 0.0)
                ledger[(hold.tenant, period, key)] += actual
            return max(hold.amount - actual, 0.0)

    def release(self, reservation_id: str) -> None:
        with self._lock:
            self._holds.pop(reservation_id, None)

    def expired(self, now: datetime) -> list[Hold]:
        with self._lock:
            return [h for h in self._holds.values() if h.expires_at <= now]

    def spent(self, tenant_id: str, period: str, now: datetime) -> float:
        with self._lock:
            return self._spent.get((tenant_id, period, period_key(period, now)), 0.0)

    # ------------------------------------------------------------ pins

    def set_pin(self, tenant_id: str, session: str, model: str, now: datetime) -> None:
        with self._lock:
            self._pins[(tenant_id, session)] = SessionPin(model, now)
