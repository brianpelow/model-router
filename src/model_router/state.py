"""Runtime state: budgets, reservations, breakers, session pins and the kill switch.

Framework sections 4.2 and 4.3. InMemoryStateStore is the reference implementation
and the test double. Batch 5 adds a DynamoDB store with the same interface, using
conditional writes where this one uses a lock.
"""

from __future__ import annotations

import heapq
import math
import threading
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .model import Downgrade, Policy, SessionPin, Snapshot, Tenant


class StateUnavailable(RuntimeError):
    """The state store could not be read or written. Requests fail closed unless the
    tenant declares fail-open (section 6.3)."""


RATE_WINDOW = timedelta(seconds=60)
SETTLED_RETENTION = timedelta(minutes=15)


def period_key(period: str, now: datetime) -> str:
    day = now.astimezone(UTC).date()
    return day.isoformat() if period == "day" else day.strftime("%Y-%m")


@dataclass
class Hold:
    reservation_id: str
    tenant: str
    amount: float
    periods: tuple[tuple[int, str], ...]
    overage: bool
    expires_at: datetime
    first_model: str
    decision_id: str
    # The budget whose overage this hold draws on. Every other budget is charged as usual,
    # so spending overage never gets around a second budget (ADR 0013, item 1).
    overage_budget: tuple[int, str] | None = None
    currency: str = ""


class InMemoryStateStore:
    """Thread-safe state with atomic reservation. A hold either fits every budget or fails.

    Budgets are keyed by their position in the tenant's list and their period key, so two
    budgets with the same period never share a ledger.
    """

    def __init__(self, policy: Policy):
        self._policy = policy
        self._lock = threading.Lock()
        self._spent: dict[tuple[str, int, str], float] = {}
        self._overage_spent: dict[tuple[str, int, str], float] = {}
        self._holds: dict[str, Hold] = {}
        self._settled: dict[str, tuple[Hold, float]] = {}
        self._settled_expiry: list = []  # heap of (hold expiry, reservation id)
        self._pins: dict[tuple[str, str], SessionPin] = {}
        self._rate: dict[str, deque] = {}  # tenant -> (time, tokens)
        # Running totals, so no request rescans a window or every hold (ADR 0020).
        self._rate_tokens: dict[str, int] = {}
        self._held_totals: dict[tuple[str, int, str], list[float]] = {}  # [normal, overage]
        self._open_holds: dict[str, int] = {}
        self.breakers_open: set[str] = set()
        self.blocked_models: set[str] = set()
        self.disabled_tenants: set[str] = set()

    def set_policy(self, policy: Policy) -> None:
        """Use a newly loaded policy for budgets and rate limits from now on."""
        with self._lock:
            self._policy = policy

    # ------------------------------------------------------------ budgets

    def _held(self, tenant: str, budget: tuple[int, str]) -> tuple[float, float]:
        """(held against the budget, held against its overage)."""
        normal, over = self._held_totals.get((tenant, *budget), (0.0, 0.0))
        return max(normal, 0.0), max(over, 0.0)

    def _index(self, hold: Hold, sign: int) -> None:
        """Add a hold to the running totals (sign 1) or take it out (sign -1)."""
        for key in hold.periods:
            totals = self._held_totals.setdefault((hold.tenant, *key), [0.0, 0.0])
            totals[1 if key == hold.overage_budget else 0] += sign * hold.amount
            if not self._holds_for(hold.tenant):
                totals[0] = totals[1] = 0.0  # no float residue once nothing is held

    def _holds_for(self, tenant: str) -> bool:
        return self._open_holds.get(tenant, 0) > 0

    def _take(self, reservation_id: str) -> Hold | None:
        hold = self._holds.pop(reservation_id, None)
        if hold is not None:
            self._open_holds[hold.tenant] -= 1
            self._index(hold, -1)
        return hold

    def _budget_state(self, tenant: Tenant, now: datetime):
        """Per budget: (key, remaining, overage remaining or None, downgrade rule)."""
        out = []
        for i, b in enumerate(tenant.budgets):
            key = (i, period_key(b.period, now))
            held, held_over = self._held(tenant.id, key)
            left = b.limit - self._spent.get((tenant.id, *key), 0.0) - held
            over = None
            if b.on_exhaust == "downgrade" and b.downgrade_rule and b.overage_limit is not None:
                over = b.overage_limit - self._overage_spent.get((tenant.id, *key), 0.0)
                over -= held_over
            out.append((key, left, over, b.downgrade_rule))
        return out

    def _remaining(self, tenant: Tenant, now: datetime):
        """(budget_remaining, downgrade, overage budget key).

        The binding budget is the one with the least remaining. If it downgrades, the
        overage available is its own overage, capped by what every other budget has left.
        """
        state = self._budget_state(tenant, now)
        if not state:
            return math.inf, None, None
        key, left, over, rule = min(state, key=lambda s: (s[1], s[0][0]))
        if over is None:
            return max(left, 0.0), None, None
        others = [s[1] for s in state if s[0] != key]
        available = min([over, *others])
        return max(left, 0.0), Downgrade(rule, max(available, 0.0)), key

    def snapshot(self, tenant_id: str, session: str | None, now: datetime) -> Snapshot:
        with self._lock:
            tenant = self._policy.tenants.get(tenant_id)
            remaining, downgrade, _ = self._remaining(tenant, now) if tenant else (0.0, None, None)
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
        currency: str,
    ) -> bool:
        """Atomically place a hold if it fits. The in-memory analogue of a conditional write."""
        with self._lock:
            tenant = self._policy.tenants[tenant_id]
            remaining, downgrade, overage_key = self._remaining(tenant, now)
            if overage and downgrade is None:
                return False
            limit = downgrade.overage_remaining if overage else remaining
            if amount > limit:
                return False
            periods = tuple((i, period_key(b.period, now)) for i, b in enumerate(tenant.budgets))
            hold = Hold(
                reservation_id,
                tenant_id,
                amount,
                periods,
                overage,
                expires_at,
                first_model,
                decision_id,
                overage_key if overage else None,
                currency,
            )
            self._place(hold)
            return True

    def _place(self, hold: Hold) -> None:
        """Record a hold and add it to the running totals. Call with the lock held."""
        self._holds[hold.reservation_id] = hold
        self._open_holds[hold.tenant] = self._open_holds.get(hold.tenant, 0) + 1
        self._index(hold, 1)

    def _charge(self, hold: Hold, amount: float) -> None:
        for key in hold.periods:
            ledger = self._overage_spent if key == hold.overage_budget else self._spent
            ledger[(hold.tenant, *key)] = ledger.get((hold.tenant, *key), 0.0) + amount

    def settle(self, reservation_id: str, actual: float) -> float | None:
        """Convert a hold to actual spend and return the amount released.

        Idempotent: settling a hold that was already settled, for example by the expired-hold
        reconciler while the call was still running, charges only the difference and returns
        None. That is the true-up for a request that outlived its hold (ADR 0013, item 2).
        """
        with self._lock:
            hold = self._take(reservation_id)
            if hold is None:
                if reservation_id not in self._settled:
                    raise KeyError(reservation_id)
                hold, charged = self._settled[reservation_id]
                self._charge(hold, actual - charged)
                self._settled[reservation_id] = (hold, actual)
                return None
            self._charge(hold, actual)
            self._settled[reservation_id] = (hold, actual)
            heapq.heappush(self._settled_expiry, (hold.expires_at, reservation_id))
            return max(hold.amount - actual, 0.0)

    def prune_settled(self, now: datetime) -> int:
        """Forget settled holds once no late settle can reach them. Returns how many.

        A hold expires a full deadline plus a margin after its request started, and the
        reconciler settles it only then, so any request still running at that point is
        already past its deadline. SETTLED_RETENTION after expiry covers that overrun.
        Without this the store grew by one entry per request for the life of the
        process (ADR 0020). The heap is ordered by expiry, not by settle time, so a hold
        with a long deadline never keeps short ones alive or lets them go early.
        """
        cutoff = now - SETTLED_RETENTION
        dropped = 0
        with self._lock:
            while self._settled_expiry and self._settled_expiry[0][0] < cutoff:
                _, rid = heapq.heappop(self._settled_expiry)
                self._settled.pop(rid, None)
                dropped += 1
        return dropped

    def release(self, reservation_id: str) -> None:
        with self._lock:
            self._take(reservation_id)

    def expired(self, now: datetime) -> list[Hold]:
        with self._lock:
            return [h for h in self._holds.values() if h.expires_at <= now]

    def spent(self, tenant_id: str, period: str, now: datetime) -> float:
        """Spend charged to the tenant's first budget with this period."""
        with self._lock:
            budgets = self._policy.tenants[tenant_id].budgets
            i = next(i for i, b in enumerate(budgets) if b.period == period)
            return self._spent.get((tenant_id, i, period_key(period, now)), 0.0)

    def overage_spent(self, tenant_id: str, period: str, now: datetime) -> float:
        with self._lock:
            budgets = self._policy.tenants[tenant_id].budgets
            i = next(i for i, b in enumerate(budgets) if b.period == period)
            return self._overage_spent.get((tenant_id, i, period_key(period, now)), 0.0)

    def charge(self, tenant_id: str, amount: float, now: datetime) -> None:
        """Record spend with no hold: observe mode and fail-open requests (P9, section 6.3).

        Nothing was reserved, so nothing is enforced, but the spend still counts against
        every budget so the exceptions report and later requests see it.
        """
        with self._lock:
            tenant = self._policy.tenants[tenant_id]
            for i, b in enumerate(tenant.budgets):
                key = (tenant_id, i, period_key(b.period, now))
                self._spent[key] = self._spent.get(key, 0.0) + amount

    # ------------------------------------------------------------ rate limits

    def admit(self, tenant_id: str, tokens: int, now: datetime) -> float | None:
        """Count a request against the tenant's rate limits over the last 60 seconds.

        Returns None if it is admitted, or the seconds until it would be (429 with
        Retry-After). A refused request is not counted.
        """
        with self._lock:
            tenant = self._policy.tenants[tenant_id]
            rpm, tpm = tenant.requests_per_minute, tenant.tokens_per_minute
            if rpm is None and tpm is None:
                return None
            q = self._rate.setdefault(tenant_id, deque())
            used = self._rate_tokens.get(tenant_id, 0)
            while q and q[0][0] <= now - RATE_WINDOW:
                used -= q.popleft()[1]
            self._rate_tokens[tenant_id] = used
            over_requests = rpm is not None and len(q) + 1 > rpm
            over_tokens = tpm is not None and used + tokens > tpm
            if over_requests or over_tokens:
                if not q:
                    return RATE_WINDOW.total_seconds()  # a single request over the token cap
                return max((q[0][0] + RATE_WINDOW - now).total_seconds(), 1.0)
            q.append((now, tokens))
            self._rate_tokens[tenant_id] = used + tokens
            return None

    # ------------------------------------------------------------ pins

    def set_pin(self, tenant_id: str, session: str, model: str, now: datetime) -> None:
        with self._lock:
            self._pins[(tenant_id, session)] = SessionPin(model, now)
