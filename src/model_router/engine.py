"""The routing decision. A pure function of request, policy, catalog and snapshot (P1).

Framework section 4.1 steps 1 to 9, Appendix B, and the clarifications in
ADR 0010 and ADR 0011. Dispatch, retries and settlement (steps 10 to 12)
belong to the runtime in batch 4. This module decides and computes the hold.

Nothing here reads files, the clock, the network or randomness. The import
contract in tests/test_import_contract.py enforces that.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from . import meter
from .model import Catalog, ConfigError, Model, Policy, Request, Rule, Snapshot

FILTER_ORDER = (
    "E_STATUS",
    "E_DATA_CLASS",
    "E_RESIDENCY",
    "E_CAPABILITY",
    "E_CONTEXT",
    "E_COST_CEILING",
    "E_QUALITY_FLOOR",
    "E_CIRCUIT_OPEN",
    "E_BUDGET",
)
POLICY_CODES = frozenset(FILTER_ORDER[:7])
KNOWN_HEADERS = frozenset(
    {"X-Route-Task", "X-Route-Data-Class", "X-Route-Session", "X-Route-Dry-Run", "X-Route-Version"}
)
ATTR_PREFIX = "X-Route-Attr-"
DEFAULT_TASK = "chat"


@dataclass(frozen=True)
class Refusal:
    status: int
    code: str
    detail: str = ""


@dataclass(frozen=True)
class Elimination:
    model: str
    code: str


@dataclass(frozen=True)
class Decision:
    tenant: str
    attributes: dict[str, tuple[object, str]]
    rule_id: str | None
    eliminated: tuple[Elimination, ...]
    ranked: tuple[str, ...]
    pin: str = "none"
    hint: str = "none"
    affinity_broken: bool = False
    delegated_selection: bool = False
    hold: float | None = None
    refusal: Refusal | None = None
    worst_case: dict[str, float] = field(default_factory=dict)
    max_attempts: int = 1
    mode: str = "enforce"
    downgraded: bool = False
    attesters: dict[str, str] = field(default_factory=dict)

    @property
    def dispatched(self) -> bool:
        return self.refusal is None


def _refuse(request: Request, status: int, code: str, detail: str, attributes=None) -> Decision:
    return Decision(
        tenant=request.tenant,
        attributes=attributes or {},
        rule_id=None,
        eliminated=(),
        ranked=(),
        refusal=Refusal(status, code, detail),
    )


def _route_headers(headers: dict[str, str]) -> tuple[dict[str, str], str | None]:
    """Routing headers with case-insensitive names (ADR 0011, item 9). HTTP/2 lowercases
    every header name, so the canonical form is restored here. A header given twice under
    different cases is returned as the duplicate, because no one value can be trusted
    (ADR 0013, item 5)."""
    canonical = {h.lower(): h for h in KNOWN_HEADERS}
    out: dict[str, str] = {}
    duplicate = None
    for name, value in sorted(headers.items()):
        low = name.lower()
        if not low.startswith("x-route-"):
            continue
        if low.startswith(ATTR_PREFIX.lower()):
            key = ATTR_PREFIX + low[len(ATTR_PREFIX) :]
        else:
            key = canonical.get(low, low)
        if key in out and duplicate is None:
            duplicate = key
        out[key] = value
    return out, duplicate


def _normalize(request: Request, policy: Policy, snapshot: Snapshot):
    """Step 2. Returns (attributes, custom, refusal). Callers can narrow, never widen (P8).

    Check order (ADR 0011, item 2): header names and values, undeclared attributes, task
    entitlement, data class entitlement, attester credentials. Within each check, headers
    are examined in sorted order so the first reported problem never depends on dict order.
    """
    tenant = policy.tenants.get(request.tenant)
    if tenant is None or tenant.id in snapshot.disabled_tenants:
        return None, None, (400, "E_ENTITLEMENT", f"tenant {request.tenant!r} not entitled")

    headers, duplicate = _route_headers(request.headers)
    if duplicate is not None:
        return None, None, (400, "E_BAD_HEADER", f"header {duplicate!r} given more than once")
    names = sorted(headers)

    for name in names:
        if not name.startswith(ATTR_PREFIX) and name not in KNOWN_HEADERS:
            return None, None, (400, "E_BAD_HEADER", f"unknown header {name!r}")
    data_class = headers.get("X-Route-Data-Class")
    if data_class is not None and data_class not in policy.data_classes:
        return None, None, (400, "E_BAD_HEADER", f"unknown data class {data_class!r}")
    attrs = {n[len(ATTR_PREFIX) :]: headers[n] for n in names if n.startswith(ATTR_PREFIX)}
    for attr_name, value in attrs.items():
        attr = policy.attributes.get(attr_name)
        if attr is not None and value not in attr.values:
            return None, None, (400, "E_BAD_HEADER", f"{attr_name}={value!r} not allowed")
    for attr_name in attrs:
        if attr_name not in policy.attributes:
            return None, None, (400, "E_UNDECLARED_ATTRIBUTE", f"undeclared {attr_name!r}")

    attributes: dict[str, tuple[object, str]] = {}
    task = headers.get("X-Route-Task")
    attributes["task_type"] = (task or DEFAULT_TASK, "supplied" if task else "defaulted")
    if attributes["task_type"][0] not in tenant.task_types:
        return None, None, (400, "E_ENTITLEMENT", "task type outside entitlement")

    tenant_max = policy.tenant_max_class(tenant)
    if data_class is None:
        attributes["data_class"] = (tenant_max, "defaulted")
    elif policy.class_rank(data_class) > policy.class_rank(tenant_max):
        return None, None, (400, "E_ENTITLEMENT", "data class above entitlement")
    else:
        attributes["data_class"] = (data_class, "supplied")

    for attr_name in attrs:
        attr = policy.attributes[attr_name]
        if attr.source == "attested" and request.attester not in attr.attesters:
            return None, None, (400, "E_ENTITLEMENT", f"{attr_name} needs an attester credential")

    attributes["max_tokens"] = meter.capped_max_tokens(request.max_tokens, policy.max_output_tokens)
    attesters = {}
    for attr_name in sorted(attrs):
        attested = policy.attributes[attr_name].source == "attested"
        attributes[attr_name] = (attrs[attr_name], "attested" if attested else "supplied")
        if attested:
            attesters[attr_name] = request.attester
    return attributes, {"headers": headers, "attrs": attrs, "attesters": attesters}, None


def _matches(rule: Rule, tenant_id: str, attributes, custom, input_tokens: int) -> bool:
    """Step 4. Every condition a rule states must hold. An empty match is the catch-all."""
    m = rule.match
    if "task_type" in m and m["task_type"] != attributes["task_type"][0]:
        return False
    if "data_class" in m and m["data_class"] != attributes["data_class"][0]:
        return False
    if "tenant" in m and m["tenant"] != tenant_id:
        return False
    if "token_estimate" in m:
        lo = m["token_estimate"].get("min")
        hi = m["token_estimate"].get("max")
        if (lo is not None and input_tokens < lo) or (hi is not None and input_tokens > hi):
            return False
    return all(custom["attrs"].get(k) == v for k, v in (m.get("attributes") or {}).items())


def _first_failure(
    model: Model,
    rule: Rule,
    policy: Policy,
    tenant_residency: frozenset[str],
    data_class: str,
    input_tokens: int,
    max_tokens: int,
    snapshot: Snapshot,
    cost: float,
    budget: float,
) -> str | None:
    """Step 6. The first filter the model fails, in Appendix B order, or None."""
    today = snapshot.utc_date
    if (
        model.status == "blocked"
        or model.id in snapshot.blocked_models
        or (model.retire_after is not None and today > model.retire_after)
    ):
        return "E_STATUS"
    if data_class not in model.data_classes_allowed:
        return "E_DATA_CLASS"
    if not set(model.residency) <= tenant_residency:
        return "E_RESIDENCY"
    if not rule.capabilities_required <= model.capabilities:
        return "E_CAPABILITY"
    if input_tokens + meter.worst_case_output(model, max_tokens) > model.context_window:
        return "E_CONTEXT"
    if rule.max_cost_per_request is not None and cost > rule.max_cost_per_request:
        return "E_COST_CEILING"
    if rule.min_quality_tier is not None and model.quality_rank < rule.min_quality_tier:
        return "E_QUALITY_FLOOR"
    if model.id in snapshot.breakers_open:
        return "E_CIRCUIT_OPEN"
    if cost > budget:
        return "E_BUDGET"
    return None


def _sort_key(rule: Rule, model: Model, cost: float, position: int):
    """Step 7 strategy keys (ADR 0010, item 8). Ties break on catalog id."""
    if rule.strategy == "ordered":
        return (position, model.id)
    if rule.strategy == "cheapest_eligible":
        return (cost, model.id)
    if rule.strategy == "lowest_latency_eligible":
        return (model.latency_tier, model.id)
    if rule.strategy == "highest_quality_within_cost":
        return (-model.quality_rank, model.id)
    raise ConfigError(f"rule {rule.id}: unknown strategy {rule.strategy!r}")


def _refusal_for_empty(eliminated: list[Elimination]) -> tuple[int, str]:
    """Step 8 (ADR 0010, item 11)."""
    runtime = [e.code for e in eliminated if e.code not in POLICY_CODES]
    if not runtime:
        return 422, "E_NO_ELIGIBLE"
    if all(code == "E_BUDGET" for code in runtime):
        return 402, "E_BUDGET"
    return 503, "E_ALL_UNAVAILABLE"


def decide(request: Request, policy: Policy, catalog: Catalog, snapshot: Snapshot) -> Decision:
    """Decide which models may serve a request and in what order, and compute the hold."""
    attributes, custom, refused = _normalize(request, policy, snapshot)
    if refused is not None:
        return _refuse(request, *refused)
    tenant = policy.tenants[request.tenant]
    rule = next(
        (
            r
            for r in policy.rules
            if _matches(r, tenant.id, attributes, custom, request.estimated_input_tokens)
        ),
        None,
    )
    if rule is None:
        return _refuse(request, 422, "E_NO_ELIGIBLE", "no rule matched", attributes)
    decision = _decide_rule(
        rule, request, policy, catalog, snapshot, attributes, custom, snapshot.budget_remaining
    )
    decision = replace(decision, attesters=dict(custom["attesters"]))
    budget_refusal = decision.refusal is not None and decision.refusal.code == "E_BUDGET"
    if budget_refusal and snapshot.downgrade is not None:
        # Budget downgrade (section 3.2, ADRs 0012 and 0013): the exhausted tenant routes
        # through the downgrade rule, spending from its overage allowance. The matched rule's
        # capability and quality requirements still apply, so a downgrade changes only which
        # candidates are tried and what they may cost. If the downgrade cannot serve the
        # request, the original budget refusal stands.
        target = next((r for r in policy.rules if r.id == snapshot.downgrade.rule_id), None)
        if target is None:
            raise ConfigError(f"downgrade rule {snapshot.downgrade.rule_id!r} is not in the policy")
        floors = [t for t in (rule.min_quality_tier, target.min_quality_tier) if t is not None]
        target = replace(
            target,
            capabilities_required=target.capabilities_required | rule.capabilities_required,
            min_quality_tier=max(floors) if floors else None,
        )
        downgraded = _decide_rule(
            target,
            request,
            policy,
            catalog,
            snapshot,
            attributes,
            custom,
            snapshot.downgrade.overage_remaining,
        )
        if downgraded.refusal is None:
            return replace(downgraded, downgraded=True, attesters=decision.attesters)
    return decision


def _decide_rule(
    rule: Rule,
    request: Request,
    policy: Policy,
    catalog: Catalog,
    snapshot: Snapshot,
    attributes,
    custom,
    budget: float,
) -> Decision:
    """Steps 5 to 9 for one rule, spending against the given budget."""
    if request.capabilities - rule.capabilities_required:
        # The body's structure needs these capabilities (ADR 0014, item 2). They join the
        # rule's own, so E_CAPABILITY removes any model that could not serve the request.
        rule = replace(
            rule, capabilities_required=rule.capabilities_required | request.capabilities
        )
    tenant = policy.tenants[request.tenant]
    data_class = attributes["data_class"][0]
    max_tokens = attributes["max_tokens"][0]
    input_tokens = request.estimated_input_tokens
    if rule.max_latency_tier is not None:
        raise ConfigError(f"rule {rule.id}: max_latency_tier has no reason code (ADR 0011)")
    max_attempts = rule.max_attempts or policy.default_max_attempts

    # Session pin (section 4.4, ADR 0010 items 10, 13 and 14).
    pin_state = "none"
    pinned: str | None = None
    session = custom["headers"].get("X-Route-Session")
    if rule.affinity == "sticky_until_ineligible" and session and snapshot.session_pin:
        idle = (snapshot.clock - snapshot.session_pin.last_used).total_seconds()
        if idle > policy.session_idle_seconds:
            pin_state = "expired"
        elif snapshot.session_pin.model not in rule.candidates:
            pin_state = "broken"
        else:
            pinned = snapshot.session_pin.model

    eliminated: list[Elimination] = []
    survivors: list[tuple[tuple, str]] = []
    worst: dict[str, float] = {}
    for position, model_id in enumerate(rule.candidates):
        model = catalog.models.get(model_id)
        if model is None:
            raise ConfigError(f"rule {rule.id}: candidate {model_id!r} is not in the catalog")
        cost = meter.worst_case_cost(model, input_tokens, max_tokens)
        worst[model_id] = cost
        code = _first_failure(
            model,
            rule,
            policy,
            tenant.residency,
            data_class,
            input_tokens,
            max_tokens,
            snapshot,
            cost,
            budget,
        )
        if code is None:
            survivors.append((_sort_key(rule, model, cost, position), model_id))
        else:
            eliminated.append(Elimination(model_id, code))

    ranked = [model_id for _, model_id in sorted(survivors)]

    if pinned is not None:
        if pinned in ranked:
            pin_state = "honored"
        else:
            pin_state = "broken"
            pinned = None

    # Model hint (section 3.3, ADR 0010 item 9, ADR 0011).
    hint_state = "none"
    hint = request.model_hint
    if hint is not None:
        eliminated_ids = {e.model for e in eliminated}
        if hint not in rule.candidates:
            hint_state = "ignored_unknown"
        elif hint in eliminated_ids:
            hint_state = "eliminated"
        elif pinned is not None and hint != pinned:
            hint_state = "overridden_by_pin"
        elif hint == pinned:
            hint_state = "applied"
        elif rule.strategy != "ordered":
            hint_state = "ignored_strategy"
        else:
            hint_state = "applied"
            ranked.remove(hint)
            ranked.insert(0, hint)

    if pinned is not None:
        ranked.remove(pinned)
        ranked.insert(0, pinned)

    common = dict(
        tenant=tenant.id,
        attributes=attributes,
        rule_id=rule.id,
        eliminated=tuple(eliminated),
        ranked=tuple(ranked),
        pin=pin_state,
        hint=hint_state,
        affinity_broken=pin_state == "broken",
        worst_case=worst,
        max_attempts=max_attempts,
        mode=tenant.mode,
    )

    if not ranked:
        status, code = _refusal_for_empty(eliminated)
        return Decision(**common, refusal=Refusal(status, code, "no eligible model"))

    delegated = catalog.models[ranked[0]].kind == "prompt_router"
    hold = max(worst[m] for m in ranked) * max_attempts
    if hold > budget:
        return Decision(
            **common,
            delegated_selection=delegated,
            refusal=Refusal(402, "E_BUDGET", "hold exceeds remaining budget"),
        )
    return Decision(**common, delegated_selection=delegated, hold=hold)


def attempt_order(decision: Decision) -> tuple[str, ...]:
    """Models dispatch may try, in order. Always a prefix of the ranked set (P3)."""
    if not decision.dispatched:
        return ()
    return decision.ranked[: decision.max_attempts]


def pin_after(decision: Decision, served_by: str | None, rule_affinity: str) -> str | None:
    """The pin a session holds after this request (section 4.4, PIN-SERVED-MODEL).

    The pin is the catalog id that actually served, including after fallback, and for
    a prompt router target it is the router's catalog id, never the reported member.
    """
    if rule_affinity != "sticky_until_ineligible" or served_by is None:
        return None
    if served_by not in decision.ranked:
        raise ValueError(f"{served_by!r} served but was not in the ranked set")
    return served_by
