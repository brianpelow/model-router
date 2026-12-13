"""Typed configuration and runtime inputs for the decision engine.

Everything here is a pure transformation of already-parsed data (dicts from
YAML or JSON). Reading files is the CLI's job, so this module performs no I/O.
Framework sections 3.1 to 3.3 and Appendix A.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

UNEVALUATED = "unevaluated"


class ConfigError(ValueError):
    """Configuration the engine cannot act on. Lint reports these before deploy."""


def _date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return date.fromisoformat(str(value))


def parse_instant(value: Any) -> datetime:
    """Parse an RFC 3339 timestamp. Naive values are rejected: the clock is always UTC."""
    if isinstance(value, datetime):
        instant = value
    else:
        instant = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ConfigError(f"timestamp without a time zone: {value!r}")
    return instant


@dataclass(frozen=True)
class PriceBand:
    above_input_tokens: int
    input_per_mtok: float
    output_per_mtok: float


@dataclass(frozen=True)
class Price:
    input_per_mtok: float
    output_per_mtok: float
    currency: str
    effective_date: date
    source: str
    cache_read_per_mtok: float | None = None
    cache_write_per_mtok: float | None = None
    long_context_bands: tuple[PriceBand, ...] = ()

    def rates_for(self, input_tokens: int) -> tuple[float, float]:
        """Input and output rates for a request of this size (ADR 0011, item 10).

        When the input exceeds a band's threshold, that band's rates apply to the whole
        request. The highest threshold exceeded wins.
        """
        applicable = [b for b in self.long_context_bands if input_tokens > b.above_input_tokens]
        if not applicable:
            return self.input_per_mtok, self.output_per_mtok
        band = max(applicable, key=lambda b: b.above_input_tokens)
        return band.input_per_mtok, band.output_per_mtok


@dataclass(frozen=True)
class Model:
    id: str
    kind: str
    provider: str
    provider_model_id: str
    regions: tuple[str, ...]
    residency: tuple[str, ...]
    context_window: int
    max_output_tokens: int
    capabilities: frozenset[str]
    data_classes_allowed: frozenset[str]
    quality_tier: int | str
    latency_tier: int
    price: Price
    status: str
    owner: str
    risk_tier: str
    approval_ref: str
    assessment_ref: str
    members: tuple[str, ...] = ()
    retire_after: date | None = None
    quality_evidence: str | None = None
    evaluated_on: date | None = None
    family: str | None = None

    @property
    def quality_rank(self) -> int:
        """Quality tier as a number. Unevaluated ranks below tier 1 (ADR 0010, item 7)."""
        return 0 if self.quality_tier == UNEVALUATED else int(self.quality_tier)

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Model:
        p = d["price"]
        return Model(
            id=d["id"],
            kind=d["kind"],
            provider=d["provider"],
            provider_model_id=d["provider_model_id"],
            regions=tuple(d["regions"]),
            residency=tuple(d["residency"]),
            context_window=int(d["context_window"]),
            max_output_tokens=int(d["max_output_tokens"]),
            capabilities=frozenset(d.get("capabilities", ())),
            data_classes_allowed=frozenset(d["data_classes_allowed"]),
            quality_tier=d["quality_tier"],
            latency_tier=int(d["latency_tier"]),
            price=Price(
                input_per_mtok=float(p["input_per_mtok"]),
                output_per_mtok=float(p["output_per_mtok"]),
                currency=p["currency"],
                effective_date=_date(p["effective_date"]),
                source=p["source"],
                cache_read_per_mtok=p.get("cache_read_per_mtok"),
                cache_write_per_mtok=p.get("cache_write_per_mtok"),
                long_context_bands=tuple(
                    PriceBand(
                        int(b["above_input_tokens"]),
                        float(b["input_per_mtok"]),
                        float(b["output_per_mtok"]),
                    )
                    for b in p.get("long_context_bands", ())
                ),
            ),
            status=d["status"],
            owner=d["owner"],
            risk_tier=d["risk_tier"],
            approval_ref=d["approval_ref"],
            assessment_ref=d["assessment_ref"],
            members=tuple(d.get("members", ())),
            retire_after=_date(d.get("retire_after")),
            quality_evidence=d.get("quality_evidence"),
            evaluated_on=_date(d.get("evaluated_on")),
            family=d.get("family"),
        )


@dataclass(frozen=True)
class Catalog:
    models: dict[str, Model]

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Catalog:
        models = [Model.from_dict(m) for m in d["models"]]
        ids = [m.id for m in models]
        if len(ids) != len(set(ids)):
            raise ConfigError("duplicate model id in catalog")
        currencies = {m.price.currency for m in models}
        if len(currencies) > 1:
            # Section 3.1: one currency per deployment. Costs are summed across models, so a
            # second currency would be added as if it were the first (ADR 0013, item 12).
            raise ConfigError(f"catalog mixes currencies {sorted(currencies)}")
        return Catalog({m.id: m for m in models})


@dataclass(frozen=True)
class Attribute:
    name: str
    values: frozenset[str]
    source: str
    attesters: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Budget:
    period: str
    limit: float
    on_exhaust: str
    warn_at: float | None = None
    downgrade_rule: str | None = None
    overage_limit: float | None = None


@dataclass(frozen=True)
class Tenant:
    id: str
    task_types: frozenset[str]
    max_data_class: str | None
    residency: frozenset[str]
    mode: str
    fail_mode: str
    review_by: date | None = None
    content_capture: bool = False
    budgets: tuple[Budget, ...] = ()


@dataclass(frozen=True)
class Rule:
    id: str
    match: dict[str, Any]
    candidates: tuple[str, ...]
    strategy: str
    max_cost_per_request: float | None = None
    min_quality_tier: int | None = None
    max_latency_tier: int | None = None
    capabilities_required: frozenset[str] = frozenset()
    affinity: str = "none"
    max_attempts: int | None = None


@dataclass(frozen=True)
class Policy:
    data_classes: tuple[str, ...]
    default_data_class: str
    max_output_tokens: int
    session_idle_seconds: int
    default_max_attempts: int
    attributes: dict[str, Attribute]
    tenants: dict[str, Tenant]
    rules: tuple[Rule, ...]
    raw: dict[str, Any] = field(repr=False, compare=False, default_factory=dict)

    def class_rank(self, name: str) -> int:
        return self.data_classes.index(name)

    def tenant_max_class(self, tenant: Tenant) -> str:
        return tenant.max_data_class or self.default_data_class

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Policy:
        defaults = d["defaults"]
        reserved = {"task_type", "data_class", "max_tokens"} & {
            a["name"] for a in d.get("attributes", ())
        }
        if reserved:
            raise ConfigError(f"attribute names reserved by the router: {sorted(reserved)}")
        attributes = {
            a["name"]: Attribute(
                name=a["name"],
                values=frozenset(a["values"]),
                source=a["source"],
                attesters=frozenset(a.get("attesters", ())),
            )
            for a in d.get("attributes", ())
        }
        tenants = {}
        for t in d["tenants"]:
            ent = t["entitlements"]
            tenants[t["id"]] = Tenant(
                id=t["id"],
                task_types=frozenset(ent["task_types"]),
                max_data_class=ent.get("max_data_class"),
                residency=frozenset(ent["residency"]),
                mode=t["mode"],
                fail_mode=t["fail_mode"],
                review_by=_date(t.get("review_by")),
                content_capture=bool(t.get("content_capture", False)),
                budgets=tuple(
                    Budget(
                        period=b["period"],
                        limit=float(b["limit"]),
                        on_exhaust=b["on_exhaust"],
                        warn_at=b.get("warn_at"),
                        downgrade_rule=b.get("downgrade_rule"),
                        overage_limit=b.get("overage_limit"),
                    )
                    for b in t.get("budgets", ())
                ),
            )
        rules = []
        for r in d["rules"]:
            c = r.get("constraints", {}) or {}
            fb = r.get("fallback") or {}
            rules.append(
                Rule(
                    id=r["id"],
                    match=dict(r.get("match") or {}),
                    candidates=tuple(r["candidates"]),
                    strategy=r["strategy"],
                    max_cost_per_request=c.get("max_cost_per_request"),
                    min_quality_tier=c.get("min_quality_tier"),
                    max_latency_tier=c.get("max_latency_tier"),
                    capabilities_required=frozenset(c.get("capabilities_required", ())),
                    affinity=r.get("affinity", "none"),
                    max_attempts=fb.get("max_attempts"),
                )
            )
        default_fb = defaults.get("fallback") or {}
        return Policy(
            data_classes=tuple(defaults["data_classes"]),
            default_data_class=defaults["default_data_class"],
            max_output_tokens=int(defaults["max_output_tokens"]),
            session_idle_seconds=int(defaults["session_idle_seconds"]),
            default_max_attempts=int(default_fb.get("max_attempts", 1)),
            attributes=attributes,
            tenants=tenants,
            rules=tuple(rules),
            raw=d,
        )


@dataclass(frozen=True)
class Request:
    """What the engine needs from a request. It never sees prompt content (P7)."""

    tenant: str
    headers: dict[str, str]
    estimated_input_tokens: int
    max_tokens: int | None = None
    model_hint: str | None = None
    attester: str | None = None


@dataclass(frozen=True)
class SessionPin:
    model: str
    last_used: datetime


@dataclass(frozen=True)
class Downgrade:
    """Present when the binding budget is exhausted and allows a downgrade (ADR 0012)."""

    rule_id: str
    overage_remaining: float


@dataclass(frozen=True)
class Snapshot:
    """Runtime state captured before deciding. Written into the decision record (P1)."""

    clock: datetime
    budget_remaining: float
    breakers_open: frozenset[str] = frozenset()
    session_pin: SessionPin | None = None
    blocked_models: frozenset[str] = frozenset()
    disabled_tenants: frozenset[str] = frozenset()
    downgrade: Downgrade | None = None

    @property
    def utc_date(self) -> date:
        """The calendar date of the clock in UTC, whatever offset the instant carries."""
        return self.clock.astimezone(UTC).date()
