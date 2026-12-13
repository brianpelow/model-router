"""Policy and catalog lint, and change classification for review tiers.

Framework sections 4.5 and 8.2. Lint is deterministic: it takes parsed
documents, the JSON Schemas and today's date as arguments, and reads nothing
itself. Every finding names the requirement ID it enforces.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

ERROR, WARNING = "error", "warning"


@dataclass(frozen=True)
class Finding:
    rule: str
    severity: str
    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.severity.upper():7} {self.rule:24} {self.where}: {self.message}"


def _schema_findings(doc, schema, label) -> list[Finding]:
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    out = []
    for err in sorted(validator.iter_errors(doc), key=lambda e: list(e.absolute_path)):
        where = label + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in err.path)
        out.append(Finding("LINT-SCHEMA", ERROR, where, err.message))
    return out


def _as_date(value) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def _range_covers(outer: dict, inner: dict | None) -> bool:
    lo, hi = outer.get("min"), outer.get("max")
    ilo, ihi = (inner or {}).get("min"), (inner or {}).get("max")
    lo_ok = lo is None or lo <= 0 or (ilo is not None and lo <= ilo)
    hi_ok = hi is None or (ihi is not None and ihi <= hi)
    return lo_ok and hi_ok


def _shadows(earlier: dict, later: dict) -> bool:
    """True when every request the later rule matches, the earlier rule matches first.

    Each condition the earlier rule states must be implied by the later rule's match:
    equal values, a token range that contains the later range, and attribute
    conditions the later rule also requires."""
    for key, value in earlier.items():
        if key == "token_estimate":
            if not _range_covers(value, later.get("token_estimate")):
                return False
        elif key == "attributes":
            later_attrs = later.get("attributes") or {}
            if any(later_attrs.get(k) != v for k, v in value.items()):
                return False
        elif later.get(key) != value:
            return False
    return True


def lint(
    policy: dict[str, Any],
    catalog: dict[str, Any],
    today: date,
    policy_schema: dict,
    catalog_schema: dict,
) -> list[Finding]:
    findings = _schema_findings(policy, policy_schema, "policy")
    findings += _schema_findings(catalog, catalog_schema, "catalog")
    if findings:
        return findings  # Structural errors first. Later checks assume a valid shape.

    defaults = policy["defaults"]
    classes = defaults["data_classes"]
    models = {m["id"]: m for m in catalog["models"]}
    rules = policy["rules"]
    tenants = policy["tenants"]
    f = findings.append

    # Data classes must come from the declared, ordered list.
    if defaults["default_data_class"] not in classes:
        f(Finding("LINT-SCHEMA", ERROR, "policy.defaults", "default_data_class not declared"))
    for t in tenants:
        mx = t["entitlements"].get("max_data_class")
        if mx is not None and mx not in classes:
            f(Finding("LINT-SCHEMA", ERROR, f"tenant {t['id']}", f"unknown class {mx!r}"))
    for m in catalog["models"]:
        for c in m["data_classes_allowed"]:
            if c not in classes:
                f(Finding("LINT-SCHEMA", ERROR, f"model {m['id']}", f"unknown class {c!r}"))

    # LINT-CATCH-ALL and LINT-SHADOWED.
    if not rules or rules[-1].get("match"):
        f(
            Finding(
                "LINT-CATCH-ALL", ERROR, "policy.rules", "the last rule must have an empty match"
            )
        )
    for j, later in enumerate(rules):
        for earlier in rules[:j]:
            if _shadows(earlier.get("match") or {}, later.get("match") or {}):
                f(
                    Finding(
                        "LINT-SHADOWED",
                        ERROR,
                        f"rule {later['id']}",
                        f"unreachable: rule {earlier['id']} matches everything it matches",
                    )
                )
                break

    referenced = set()
    for r in rules:
        where = f"rule {r['id']}"
        cands = r["candidates"]
        referenced.update(cands)
        unknown = [c for c in cands if c not in models]
        for c in unknown:
            f(Finding("LINT-UNKNOWN-CANDIDATE", ERROR, where, f"{c!r} is not in the catalog"))
        constraints = r.get("constraints") or {}
        if "max_latency_tier" in constraints:
            f(
                Finding(
                    "LINT-UNSUPPORTED",
                    ERROR,
                    where,
                    "max_latency_tier has no reason code in framework v1.1 (ADR 0011)",
                )
            )
        known = [models[c] for c in cands if c in models]
        rmatch = r.get("match") or {}
        possible = [rmatch["data_class"]] if rmatch.get("data_class") else classes
        reaching = [t for t in tenants if rmatch.get("tenant") in (None, t["id"])]
        needs = set(constraints.get("capabilities_required", ()))
        live = [
            m
            for m in known
            if m["status"] != "blocked"
            and needs <= set(m["capabilities"])
            and any(set(m["residency"]) <= set(t["entitlements"]["residency"]) for t in reaching)
        ]
        if known and not any(c in m["data_classes_allowed"] for m in live for c in possible):
            f(Finding("LINT-NEVER-ELIGIBLE", ERROR, where, "no candidate can ever be eligible"))
        if len(cands) == 1:
            f(Finding("LINT-SINGLE-CANDIDATE", WARNING, where, "one candidate, no fallback"))
        single = [
            c
            for c in possible
            if len({m["provider"] for m in live if c in m["data_classes_allowed"]}) == 1
        ]
        if single and len(cands) > 1:
            f(
                Finding(
                    "LINT-SINGLE-PROVIDER",
                    WARNING,
                    where,
                    f"classes {', '.join(single)} depend on one provider",
                )
            )

    for m in catalog["models"]:
        where = f"model {m['id']}"
        if m["id"] not in referenced:
            f(Finding("LINT-UNREFERENCED", WARNING, where, "no rule references this model"))
        age = (today - _as_date(m["price"]["effective_date"])).days
        if age > defaults["price_staleness_days"]:
            f(Finding("LINT-PRICE-STALE", ERROR, where, f"price is {age} days old"))
        if m.get("evaluated_on"):
            eval_age = (today - _as_date(m["evaluated_on"])).days
            if eval_age > defaults["evaluation_staleness_days"]:
                f(Finding("LINT-EVAL-STALE", WARNING, where, f"evaluation is {eval_age} days old"))
        pid = m["provider_model_id"]
        if m["kind"] == "inference_profile" and (pid.startswith("global.") or "/global." in pid):
            f(
                Finding(
                    "LINT-GLOBAL-PROFILE",
                    ERROR,
                    where,
                    "global profiles serve outside any residency",
                )
            )
        if m["kind"] == "prompt_router":
            members = [x for x in models.values() if x["provider_model_id"] in m["members"]]
            if len(members) != len(m["members"]):
                f(
                    Finding(
                        "LINT-PROMPT-ROUTER",
                        WARNING,
                        where,
                        "members not in catalog, worst-case limits unverifiable",
                    )
                )
            for x in members:
                bad = (
                    x["price"]["input_per_mtok"] > m["price"]["input_per_mtok"]
                    or x["price"]["output_per_mtok"] > m["price"]["output_per_mtok"]
                    or x["context_window"] < m["context_window"]
                    or x["max_output_tokens"] > m["max_output_tokens"]
                    or not set(x["residency"]) <= set(m["residency"])
                    or not set(m["data_classes_allowed"]) <= set(x["data_classes_allowed"])
                )
                if bad:
                    f(
                        Finding(
                            "LINT-PROMPT-ROUTER",
                            ERROR,
                            where,
                            f"limits are not the worst case of member {x['id']}",
                        )
                    )

    for t in tenants:
        if t["mode"] == "observe" and _as_date(t["review_by"]) < today:
            f(Finding("LINT-OBSERVE-REVIEW", ERROR, f"tenant {t['id']}", "review_by has passed"))
        for b in t.get("budgets", ()):
            if b["on_exhaust"] == "downgrade" and b["downgrade_rule"] not in {
                r["id"] for r in rules
            }:
                f(
                    Finding(
                        "LINT-SCHEMA",
                        ERROR,
                        f"tenant {t['id']}",
                        f"unknown downgrade_rule {b['downgrade_rule']!r}",
                    )
                )
    return findings


# ---------------------------------------------------------------- change classification

WIDENING, NARROWING, PREFERENCE, NONE = "widening", "narrowing", "preference-only", "none"
_RANK = {NONE: 0, PREFERENCE: 1, NARROWING: 2, WIDENING: 3}


@dataclass(frozen=True)
class Change:
    kind: str
    where: str
    what: str


def _cmp_number(old, new, higher_is: str, where, what) -> list[Change]:
    """Classify a numeric change where a higher value either widens or narrows."""
    if old == new:
        return []
    if old is None or new is None:
        # A limit that disappears admits more; a limit that appears admits less.
        kind = WIDENING if new is None else NARROWING
        return [Change(kind, where, f"{what} {'removed' if new is None else 'added'}")]
    up = new > old
    widens = up if higher_is == WIDENING else not up
    return [Change(WIDENING if widens else NARROWING, where, f"{what} {old} -> {new}")]


def _cmp_set(old, new, where, what) -> list[Change]:
    old, new = set(old or ()), set(new or ())
    out = []
    if new - old:
        out.append(Change(WIDENING, where, f"{what} added {sorted(new - old)}"))
    if old - new:
        out.append(Change(NARROWING, where, f"{what} removed {sorted(old - new)}"))
    return out


_MODEL_PREFERENCE = {"latency_tier", "owner", "risk_tier", "approval_ref", "assessment_ref",
                     "quality_evidence", "evaluated_on", "provider_model_id"}  # fmt: skip
_STATUS_RANK = {"blocked": 0, "deprecated": 1, "active": 1}


def _diff_model(old, new, classes) -> list[Change]:
    where = f"model {new['id']}"
    out = _cmp_set(old["data_classes_allowed"], new["data_classes_allowed"], where, "classes")
    out += _cmp_set(old["capabilities"], new["capabilities"], where, "capabilities")
    out += _cmp_set(old["residency"], new["residency"], where, "residency")
    out += _cmp_set(old["regions"], new["regions"], where, "regions")
    if old["status"] not in _STATUS_RANK or new["status"] not in _STATUS_RANK:
        out.append(Change(WIDENING, where, "unclassified status"))
    else:
        out += _cmp_number(
            _STATUS_RANK[old["status"]], _STATUS_RANK[new["status"]], WIDENING, where, "status"
        )
    out += _cmp_number(old.get("retire_after"), new.get("retire_after"), WIDENING, where, "retire")
    out += _cmp_number(old["context_window"], new["context_window"], WIDENING, where, "context")
    q = {"unevaluated": 0}
    out += _cmp_number(
        q.get(old["quality_tier"], old["quality_tier"]),
        q.get(new["quality_tier"], new["quality_tier"]),
        WIDENING,
        where,
        "quality tier",
    )
    for k in ("input_per_mtok", "output_per_mtok"):
        out += _cmp_number(old["price"][k], new["price"][k], NARROWING, where, k)
    cosmetic = {"source", "effective_date", "cache_read_per_mtok", "cache_write_per_mtok",
                "batch_rate", "service_tier"}  # fmt: skip
    for k in sorted(set(old["price"]) | set(new["price"])):
        if k in ("input_per_mtok", "output_per_mtok") or old["price"].get(k) == new["price"].get(k):
            continue
        # Currency and long-context bands change worst-case cost in ways not ranked here.
        kind = PREFERENCE if k in cosmetic else WIDENING
        out.append(Change(kind, where, f"price {k} changed"))
    handled = {"id", "kind", "provider", "data_classes_allowed", "capabilities", "residency",
               "regions", "status", "retire_after", "context_window", "quality_tier", "price",
               "max_output_tokens"} | _MODEL_PREFERENCE  # fmt: skip
    for k in sorted(set(old) | set(new)):
        if old.get(k) == new.get(k):
            continue
        if k in _MODEL_PREFERENCE or (k == "price"):
            if k != "price":
                out.append(Change(PREFERENCE, where, f"{k} changed"))
        elif k == "max_output_tokens":
            # A lower output limit lowers worst-case cost, so the model can pass more ceilings.
            out += _cmp_number(old[k], new[k], NARROWING, where, "max_output_tokens")
        elif k not in handled:
            out.append(Change(WIDENING, where, f"unclassified change to {k}"))
        elif k in ("kind", "provider"):
            out.append(Change(WIDENING, where, f"{k} changed"))
    return out


def _diff_tenant(old, new, classes, old_default, new_default) -> list[Change]:
    where = f"tenant {new['id']}"
    oe, ne = old["entitlements"], new["entitlements"]
    out = _cmp_set(oe["task_types"], ne["task_types"], where, "task types")
    out += _cmp_set(oe["residency"], ne["residency"], where, "residency")

    def rank(c):
        return classes.index(c) if c in classes else len(classes)

    out += _cmp_number(
        rank(oe.get("max_data_class") or old_default),
        rank(ne.get("max_data_class") or new_default),
        WIDENING,
        where,
        "class ceiling",
    )

    def keyed(budgets):
        seen: dict[str, int] = {}
        keyed_map = {}
        for b in budgets:
            n = seen.get(b["period"], 0)
            seen[b["period"]] = n + 1
            keyed_map[(b["period"], n)] = b
        return keyed_map

    ob, nb = keyed(old.get("budgets", ())), keyed(new.get("budgets", ()))
    for key in sorted(set(ob) | set(nb)):
        o, n = ob.get(key), nb.get(key)
        label = f"{key[0]} budget"
        if o is None or n is None:
            out.append(Change(NARROWING if o is None else WIDENING, where, f"{label} changed"))
            continue
        out += _cmp_number(o["limit"], n["limit"], WIDENING, where, label)
        out += _cmp_number(
            o.get("overage_limit"), n.get("overage_limit"), WIDENING, where, "overage limit"
        )
        if n["on_exhaust"] != o["on_exhaust"]:
            kind = WIDENING if n["on_exhaust"] == "downgrade" else NARROWING
            out.append(Change(kind, where, "budget exhaustion action"))
        if n.get("downgrade_rule") != o.get("downgrade_rule") and n["on_exhaust"] == "downgrade":
            out.append(Change(WIDENING, where, "downgrade rule changed"))
        if n.get("warn_at") != o.get("warn_at"):
            out.append(Change(PREFERENCE, where, "warning threshold"))
    relax = [
        ("mode", "observe", "observe mode"),
        ("fail_mode", "open", "fail-open"),
        ("content_capture", True, "content capture"),
    ]
    for key, relaxed_value, label in relax:
        if old.get(key) != new.get(key):
            kind = WIDENING if new.get(key) == relaxed_value else NARROWING
            out.append(Change(kind, where, f"{label} {'on' if kind == WIDENING else 'off'}"))
    handled = {"id", "entitlements", "budgets", "mode", "fail_mode", "content_capture"}
    for key in sorted(set(old) | set(new)):
        if key in handled or old.get(key) == new.get(key):
            continue
        if key == "review_by":
            later = str(new.get(key)) > str(old.get(key))
            kind = WIDENING if (new.get("mode") == "observe" and later) else PREFERENCE
        elif key == "fail_open_cap" and old.get(key) is not None and new.get(key) is not None:
            out += _cmp_number(old[key], new[key], WIDENING, where, "fail-open cap")
            continue
        else:
            kind = PREFERENCE if key in ("rate_limits", "retry_budget") else WIDENING
        out.append(Change(kind, where, f"{key} changed"))
    return out


def _diff_rule(old, new) -> list[Change]:
    where = f"rule {new['id']}"
    if (old.get("match") or {}) != (new.get("match") or {}):
        return [Change(WIDENING, where, "match changed: routing can reach different requests")]
    out = _cmp_set(old["candidates"], new["candidates"], where, "candidates")
    if list(old["candidates"]) != list(new["candidates"]) and not out:
        out.append(Change(PREFERENCE, where, "candidate order changed"))
    oc, nc = old.get("constraints") or {}, new.get("constraints") or {}
    out += _cmp_number(
        oc.get("max_cost_per_request"),
        nc.get("max_cost_per_request"),
        WIDENING,
        where,
        "cost ceiling",
    )
    out += _cmp_number(
        oc.get("min_quality_tier"), nc.get("min_quality_tier"), NARROWING, where, "quality floor"
    )
    caps = _cmp_set(oc.get("capabilities_required"), nc.get("capabilities_required"), where, "")
    out += [
        Change(NARROWING if c.kind == WIDENING else WIDENING, where, "required capabilities")
        for c in caps
    ]
    for key in ("strategy", "affinity", "fallback"):
        if old.get(key) != new.get(key):
            out.append(Change(PREFERENCE, where, f"{key} changed"))
    if oc.get("max_latency_tier") != nc.get("max_latency_tier"):
        out.append(Change(WIDENING, where, "unclassified change to max_latency_tier"))
    return out


def classify_change(
    old_policy: dict, old_catalog: dict, new_policy: dict, new_catalog: dict
) -> tuple[str, list[Change]]:
    """Classify a change for review (section 8.2). Anything unclassifiable is widening."""
    changes: list[Change] = []
    classes = new_policy["defaults"]["data_classes"]
    om = {m["id"]: m for m in old_catalog["models"]}
    nm = {m["id"]: m for m in new_catalog["models"]}
    for mid in sorted(set(om) | set(nm)):
        if mid not in om:
            changes.append(Change(PREFERENCE, f"model {mid}", "added (unreferenced until a rule)"))
        elif mid not in nm:
            changes.append(Change(NARROWING, f"model {mid}", "removed"))
        elif om[mid] != nm[mid]:
            changes += _diff_model(om[mid], nm[mid], classes)

    ot = {t["id"]: t for t in old_policy["tenants"]}
    nt = {t["id"]: t for t in new_policy["tenants"]}
    for tid in sorted(set(ot) | set(nt)):
        if tid not in ot:
            changes.append(Change(WIDENING, f"tenant {tid}", "added"))
        elif tid not in nt:
            changes.append(Change(NARROWING, f"tenant {tid}", "removed"))
        elif ot[tid] != nt[tid]:
            changes += _diff_tenant(
                ot[tid],
                nt[tid],
                classes,
                old_policy["defaults"]["default_data_class"],
                new_policy["defaults"]["default_data_class"],
            )

    orules = [r["id"] for r in old_policy["rules"]]
    nrules = [r["id"] for r in new_policy["rules"]]
    if orules != nrules:
        changes.append(Change(WIDENING, "policy.rules", "rules added, removed or reordered"))
    else:
        for o, n in zip(old_policy["rules"], new_policy["rules"], strict=True):
            if o != n:
                changes += _diff_rule(o, n)

    od, nd = old_policy["defaults"], new_policy["defaults"]
    for key in sorted(set(od) | set(nd)):
        if od.get(key) == nd.get(key):
            continue
        if key == "egress_firewall":
            exc = (nd.get(key) or {}).get("mode") == "exception"
            kind = WIDENING if exc else NARROWING
            changes.append(Change(kind, "policy.defaults", "egress firewall exception"))
        elif key in ("price_staleness_days", "evaluation_staleness_days", "retry", "breaker"):
            changes.append(Change(PREFERENCE, "policy.defaults", f"{key} changed"))
        else:
            changes.append(Change(WIDENING, "policy.defaults", f"unclassified change to {key}"))

    if (old_policy.get("attributes") or []) != (new_policy.get("attributes") or []):
        changes.append(Change(WIDENING, "policy.attributes", "declared attributes changed"))

    kind = max((c.kind for c in changes), key=_RANK.__getitem__, default=NONE)
    return kind, changes
