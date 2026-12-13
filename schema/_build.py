"""Generate the JSON Schemas in this directory.

The schemas are the contract, and this script is only how they are written:
shared definitions live in one place so the files cannot drift apart.
Run `uv run python schema/_build.py` after editing, and commit the output.
CI fails if the committed schemas differ from what this script produces.
"""

import json
from pathlib import Path

HERE = Path(__file__).parent
DIALECT = "https://json-schema.org/draft/2020-12/schema"
BASE = "https://github.com/brianpelow/model-router/schema/"
SCHEMA_VERSION = "1.0"

ID = {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,62}$"}
SHA256 = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
DATE = {"type": "string", "format": "date"}
DATETIME = {"type": "string", "format": "date-time"}
MONEY = {"type": "number", "minimum": 0}
CURRENCY = {"type": "string", "pattern": "^[A-Z]{3}$"}
NONEMPTY = {"type": "string", "minLength": 1}
FRACTION = {"type": "number", "minimum": 0, "maximum": 1}
POSINT = {"type": "integer", "minimum": 1}

FILTER_CODES = [
    "E_STATUS",
    "E_DATA_CLASS",
    "E_RESIDENCY",
    "E_CAPABILITY",
    "E_CONTEXT",
    "E_COST_CEILING",
    "E_QUALITY_FLOOR",
    "E_CIRCUIT_OPEN",
    "E_BUDGET",
]
REFUSAL_CODES = [
    "E_ENTITLEMENT",
    "E_UNDECLARED_ATTRIBUTE",
    "E_BAD_HEADER",
    "E_NO_ELIGIBLE",
    "E_BUDGET",
    "E_ALL_UNAVAILABLE",
    "E_RATE_LIMITED",
    "E_EVIDENCE_UNAVAILABLE",
    "E_DEADLINE",
]
CAPABILITIES = ["streaming", "tools", "json_mode", "vision", "reasoning"]
STRATEGIES = [
    "ordered",
    "cheapest_eligible",
    "lowest_latency_eligible",
    "highest_quality_within_cost",
]
PROVENANCE = ["supplied", "defaulted", "capped", "attested"]
ATTEMPT_OUTCOMES = [
    "ok",
    "timeout",
    "throttled",
    "server_error",
    "client_error",
    "model_mismatch",
    "stream_dropped",
    "unknown",
]
# Status and code of what the caller received after dispatch (ADR 0014, item 9).
RESULT_CODES = [
    "E_ALL_UNAVAILABLE",
    "E_DEADLINE",
    "E_MODEL_MISMATCH",
    "E_PROVIDER_REJECTED",
    "E_STREAM_INTERRUPTED",
]
PIN_STATES = ["none", "honored", "broken", "expired"]
HINT_STATES = [
    "none",
    "applied",
    "eliminated",
    "ignored_unknown",
    "ignored_strategy",
    "overridden_by_pin",
]


def obj(props, required=(), extra=False, **kw):
    out = {"type": "object", "properties": props, "additionalProperties": extra}
    if required:
        out["required"] = list(required)
    out.update(kw)
    return out


def arr(items, unique=False, min_items=0):
    out = {"type": "array", "items": items}
    if unique:
        out["uniqueItems"] = True
    if min_items:
        out["minItems"] = min_items
    return out


def doc(name, title, description, body):
    return {
        "$schema": DIALECT,
        "$id": BASE + name,
        "title": title,
        "description": description,
        **body,
    }


def schema_version():
    return {"const": SCHEMA_VERSION}


# ---------------------------------------------------------------- catalog
price = obj(
    {
        "input_per_mtok": MONEY,
        "output_per_mtok": MONEY,
        "cache_read_per_mtok": MONEY,
        "cache_write_per_mtok": MONEY,
        "long_context_bands": arr(
            obj(
                {"above_input_tokens": POSINT, "input_per_mtok": MONEY, "output_per_mtok": MONEY},
                ["above_input_tokens", "input_per_mtok", "output_per_mtok"],
            )
        ),
        "service_tier": NONEMPTY,
        "batch_rate": obj(
            {"input_per_mtok": MONEY, "output_per_mtok": MONEY},
            ["input_per_mtok", "output_per_mtok"],
        ),
        "currency": CURRENCY,
        "effective_date": DATE,
        "source": NONEMPTY,
    },
    ["input_per_mtok", "output_per_mtok", "currency", "effective_date", "source"],
)
model_entry = obj(
    {
        "id": ID,
        "kind": {"enum": ["model", "inference_profile", "prompt_router"]},
        "provider": {
            "type": "string",
            "pattern": "^[a-z][a-z0-9_]*$",
            "description": "bedrock, openai_compatible, fake, or an adapter-registered name",
        },
        "provider_model_id": NONEMPTY,
        "members": arr(NONEMPTY, unique=True, min_items=1),
        "regions": arr(NONEMPTY, unique=True, min_items=1),
        "residency": arr(NONEMPTY, unique=True, min_items=1),
        "context_window": POSINT,
        "max_output_tokens": POSINT,
        "capabilities": arr({"enum": CAPABILITIES}, unique=True),
        "data_classes_allowed": arr(NONEMPTY, unique=True, min_items=1),
        "quality_tier": {
            "oneOf": [{"type": "integer", "minimum": 1, "maximum": 5}, {"const": "unevaluated"}]
        },
        "quality_evidence": NONEMPTY,
        "evaluated_on": DATE,
        "latency_tier": {"type": "integer", "minimum": 1, "maximum": 5},
        "price": price,
        "status": {"enum": ["active", "deprecated", "blocked"]},
        "retire_after": DATE,
        "family": {
            "type": "string",
            "pattern": "^[a-z0-9][a-z0-9.-]{0,62}$",
            "description": "Tokenizer family, used by simulate to convert token counts (ADR 0012)",
        },
        "owner": NONEMPTY,
        "risk_tier": NONEMPTY,
        "approval_ref": NONEMPTY,
        "assessment_ref": NONEMPTY,
    },
    [
        "id",
        "kind",
        "provider",
        "provider_model_id",
        "regions",
        "residency",
        "context_window",
        "max_output_tokens",
        "capabilities",
        "data_classes_allowed",
        "quality_tier",
        "latency_tier",
        "price",
        "status",
        "owner",
        "risk_tier",
        "approval_ref",
        "assessment_ref",
    ],
    allOf=[
        {
            "if": {"properties": {"kind": {"const": "prompt_router"}}},
            "then": {"required": ["members"]},
            "else": {"not": {"required": ["members"]}},
        },
        {
            "if": {"properties": {"quality_tier": {"type": "integer"}}},
            "then": {"required": ["quality_evidence", "evaluated_on"]},
        },
    ],
)
CATALOG = doc(
    "catalog.schema.json",
    "Model catalog",
    "Every model the router may call. Framework section 3.1 and Appendix A.",
    obj(
        {"schema_version": schema_version(), "models": arr(model_entry, min_items=1)},
        ["schema_version", "models"],
    ),
)

# ---------------------------------------------------------------- policy
budget = obj(
    {
        "period": {"enum": ["day", "month"]},
        "limit": MONEY,
        "warn_at": FRACTION,
        "on_exhaust": {"enum": ["reject", "downgrade"]},
        "downgrade_rule": ID,
        "overage_limit": MONEY,
    },
    ["period", "limit", "on_exhaust"],
    allOf=[
        {
            "if": {"properties": {"on_exhaust": {"const": "downgrade"}}},
            "then": {"required": ["downgrade_rule", "overage_limit"]},
        }
    ],
)
tenant = obj(
    {
        "id": ID,
        "entitlements": obj(
            {
                "task_types": arr(ID, unique=True, min_items=1),
                "max_data_class": NONEMPTY,
                "residency": arr(NONEMPTY, unique=True, min_items=1),
            },
            ["task_types", "residency"],
        ),
        "budgets": arr(budget),
        "rate_limits": obj({"requests_per_minute": POSINT, "tokens_per_minute": POSINT}),
        "retry_budget": FRACTION,
        "mode": {"enum": ["enforce", "observe"]},
        "review_by": DATE,
        "fail_mode": {"enum": ["closed", "open"]},
        "fail_open_cap": POSINT,
        "content_capture": {"type": "boolean"},
    },
    ["id", "entitlements", "mode", "fail_mode"],
    allOf=[
        {"if": {"properties": {"mode": {"const": "observe"}}}, "then": {"required": ["review_by"]}},
        {
            "if": {"properties": {"fail_mode": {"const": "open"}}},
            "then": {"required": ["fail_open_cap"]},
        },
    ],
)
attribute = obj(
    {
        "name": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,30}$"},
        "values": arr(NONEMPTY, unique=True, min_items=1),
        "source": {"enum": ["caller", "attested"]},
        "attesters": arr(ID, unique=True, min_items=1),
    },
    ["name", "values", "source"],
    allOf=[
        {
            "if": {"properties": {"source": {"const": "attested"}}},
            "then": {"required": ["attesters"]},
        }
    ],
)
fallback = obj(
    {
        "max_attempts": {"type": "integer", "minimum": 1, "maximum": 5},
        "retry_on": arr({"enum": ["timeout", "throttled", "server_error"]}, unique=True),
        "per_attempt_timeout_ms": POSINT,
        "total_deadline_ms": POSINT,
        "ttft_timeout_ms": POSINT,
    },
    ["max_attempts"],
)
rule = obj(
    {
        "id": ID,
        "match": obj(
            {
                "task_type": ID,
                "data_class": NONEMPTY,
                "tenant": ID,
                "token_estimate": obj(
                    {
                        "min": {"type": "integer", "minimum": 0},
                        "max": {"type": "integer", "minimum": 0},
                    }
                ),
                "attributes": {"type": "object", "additionalProperties": NONEMPTY},
            }
        ),
        "candidates": arr(ID, unique=True, min_items=1),
        "strategy": {"enum": STRATEGIES},
        "constraints": obj(
            {
                "max_cost_per_request": MONEY,
                "min_quality_tier": {"type": "integer", "minimum": 1, "maximum": 5},
                "max_latency_tier": {"type": "integer", "minimum": 1, "maximum": 5},
                "capabilities_required": arr({"enum": CAPABILITIES}, unique=True),
            }
        ),
        "affinity": {"enum": ["none", "sticky_until_ineligible"]},
        "fallback": fallback,
    },
    ["id", "match", "candidates", "strategy"],
)
defaults = obj(
    {
        "data_classes": {
            **arr(NONEMPTY, unique=True, min_items=1),
            "description": "Ordered from least to most sensitive.",
        },
        "default_data_class": NONEMPTY,
        "max_output_tokens": POSINT,
        "max_request_bytes": POSINT,
        "price_staleness_days": POSINT,
        "evaluation_staleness_days": POSINT,
        "session_idle_seconds": POSINT,
        "control_plane_cache_seconds": POSINT,
        "egress_firewall": obj(
            {"mode": {"enum": ["on", "exception"]}, "approval_ref": NONEMPTY},
            ["mode"],
            allOf=[
                {
                    "if": {"properties": {"mode": {"const": "exception"}}},
                    "then": {"required": ["approval_ref"]},
                }
            ],
        ),
        "retry": obj({"backoff_base_ms": POSINT, "backoff_max_ms": POSINT}),
        "breaker": obj(
            {"error_rate_threshold": FRACTION, "window_seconds": POSINT, "min_requests": POSINT}
        ),
        "fallback": fallback,
    },
    [
        "data_classes",
        "default_data_class",
        "max_output_tokens",
        "max_request_bytes",
        "price_staleness_days",
        "evaluation_staleness_days",
        "session_idle_seconds",
    ],
)
POLICY = doc(
    "policy.schema.json",
    "Routing policy",
    "Tenants, budgets, declared attributes and ordered rules. Framework section 3.2 and "
    "Appendix A. Rule order, the catch-all and reachability are checked by `router lint`, "
    "not by this schema.",
    obj(
        {
            "schema_version": schema_version(),
            "defaults": defaults,
            "attributes": arr(attribute),
            "tenants": arr(tenant, min_items=1),
            "rules": arr(rule, min_items=1),
        },
        ["schema_version", "defaults", "tenants", "rules"],
    ),
)

# ---------------------------------------------------------------- request headers
REQUEST = doc(
    "request-headers.schema.json",
    "Request routing headers",
    "Routing attributes a caller may send. The request body stays a standard provider-neutral "
    "body. Framework section 3.3.",
    obj(
        {
            "X-Route-Task": ID,
            "X-Route-Data-Class": NONEMPTY,
            "X-Route-Session": {"type": "string", "pattern": "^[A-Za-z0-9._-]{1,128}$"},
            "X-Route-Dry-Run": {"enum": ["true", "false"]},
            "X-Route-Version": {"type": "string", "pattern": r"^\d+\.\d+$"},
        },
        patternProperties={"^X-Route-Attr-[a-z][a-z0-9_]{0,30}$": NONEMPTY},
    ),
)

# ---------------------------------------------------------------- records
chain = {
    "writer_id": NONEMPTY,
    "chain_epoch": {"type": "integer", "minimum": 0},
    "sequence": {"type": "integer", "minimum": 0},
    "prev_record_sha256": SHA256,
    "record_sha256": SHA256,
}
chain_required = list(chain)
cost_block = obj(
    {
        "reserved": MONEY,
        "actual": MONEY,
        "released": MONEY,
        "currency": CURRENCY,
        "price_effective_date": DATE,
    },
    ["actual", "currency"],
)
usage = obj(
    {
        "input_tokens": {"type": "integer", "minimum": 0},
        "output_tokens": {"type": "integer", "minimum": 0},
        "cache_read_tokens": {"type": "integer", "minimum": 0},
        "cache_write_tokens": {"type": "integer", "minimum": 0},
    },
    ["input_tokens", "output_tokens"],
)
DECISION = doc(
    "decision-record.schema.json",
    "Decision record",
    "Written durably before dispatch, or as the only record of a refusal. Framework section 3.4.",
    obj(
        {
            "schema_version": schema_version(),
            "record_type": {"const": "decision"},
            "decision_id": {"type": "string", "format": "uuid"},
            "timestamp": DATETIME,
            "tenant": ID,
            "mode": {"enum": ["enforce", "observe"]},
            "attributes": {
                "type": "object",
                "additionalProperties": obj(
                    {
                        "value": {"type": ["string", "integer"]},
                        "provenance": {"enum": PROVENANCE},
                        "attester": ID,
                    },
                    ["value", "provenance"],
                ),
            },
            "policy_sha256": SHA256,
            "catalog_sha256": SHA256,
            "config_provenance": obj(
                {
                    "commit": {"type": "string", "pattern": "^[0-9a-f]{40}$"},
                    "pull_request": NONEMPTY,
                    "approvers": arr(NONEMPTY),
                },
                ["commit"],
            ),
            "request": obj(
                {
                    "headers": {"type": "object", "additionalProperties": {"type": "string"}},
                    "estimated_input_tokens": {"type": "integer", "minimum": 0},
                    "max_tokens": {"oneOf": [POSINT, {"type": "null"}]},
                    "model_hint": {"oneOf": [NONEMPTY, {"type": "null"}]},
                    "attester": {"oneOf": [ID, {"type": "null"}]},
                    "capabilities": {
                        **arr({"enum": CAPABILITIES}, unique=True),
                        "description": "Capabilities the body's structure needs, never its content",
                    },
                },
                ["headers", "estimated_input_tokens", "max_tokens", "model_hint", "attester"],
                description="The routing inputs, never content. Enough to replay the decision.",
            ),
            "downgraded": {"type": "boolean"},
            "reservation_conflict": {
                "type": "boolean",
                "description": "The engine would have dispatched, but the hold lost a race to a "
                "concurrent request between snapshot and reservation. Refused with 402.",
            },
            "rate_limited": {
                "type": "boolean",
                "description": "The engine would have dispatched, but the tenant's rate limit "
                "was reached. Refused with 429.",
            },
            "observe_dispatch": {
                "oneOf": [ID, {"type": "null"}],
                "description": "Observe mode: the catalog model the caller named, which served "
                "the request whatever the decision says (P9).",
            },
            "state_snapshot": obj(
                {
                    "clock": DATETIME,
                    "fail_open": {
                        "type": "boolean",
                        "description": "The state store was unavailable and the tenant declares "
                        "fail-open, so no budget was read or reserved.",
                    },
                    "budget_remaining": {
                        "oneOf": [MONEY, {"type": "null"}],
                        "description": "null when the tenant has no budget, so spend is unlimited",
                    },
                    "breakers_open": arr(ID, unique=True),
                    "blocked_models": arr(ID, unique=True),
                    "disabled_tenants": arr(ID, unique=True),
                    "downgrade": {
                        "oneOf": [
                            {"type": "null"},
                            obj(
                                {"rule_id": ID, "overage_remaining": MONEY},
                                ["rule_id", "overage_remaining"],
                            ),
                        ]
                    },
                    "session_pin": {
                        "oneOf": [
                            {"type": "null"},
                            obj({"model": ID, "last_used": DATETIME}, ["model", "last_used"]),
                        ]
                    },
                },
                ["clock", "budget_remaining", "breakers_open"],
            ),
            "rule_id": {"oneOf": [ID, {"type": "null"}]},
            "eliminated": arr(
                obj({"model": ID, "code": {"enum": FILTER_CODES}}, ["model", "code"])
            ),
            "ranked": arr(ID),
            "pin": {"enum": PIN_STATES},
            "hint": {"enum": HINT_STATES},
            "affinity_broken": {"type": "boolean"},
            "reservation": obj(
                {"reservation_id": NONEMPTY, "hold": MONEY, "currency": CURRENCY},
                ["reservation_id", "hold", "currency"],
            ),
            "refusal": {
                "oneOf": [
                    {"type": "null"},
                    obj(
                        {
                            "status": {"enum": [400, 402, 422, 429, 503, 504]},
                            "code": {"enum": REFUSAL_CODES},
                        },
                        ["status", "code"],
                    ),
                ]
            },
            "delegated_selection": {"type": "boolean"},
            "trace_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
            "span_id": {"type": "string", "pattern": "^[0-9a-f]{16}$"},
            **chain,
        },
        [
            "schema_version",
            "record_type",
            "decision_id",
            "timestamp",
            "tenant",
            "mode",
            "attributes",
            "policy_sha256",
            "catalog_sha256",
            "config_provenance",
            "state_snapshot",
            "rule_id",
            "eliminated",
            "ranked",
            "pin",
            "hint",
            "refusal",
            "request",
            "trace_id",
            "span_id",
            *chain_required,
        ],
    ),
)
OUTCOME = doc(
    "outcome-record.schema.json",
    "Outcome record",
    "Written after dispatch and linked to its decision record by decision_id. A crash after "
    "dispatch produces a synthesized record with an unknown outcome. Framework sections 3.4 "
    "and 4.2.",
    obj(
        {
            "schema_version": schema_version(),
            "record_type": {"const": "outcome"},
            "decision_id": {"type": "string", "format": "uuid"},
            "timestamp": DATETIME,
            "attempts": arr(
                obj(
                    {
                        "model": ID,
                        "outcome": {"enum": ATTEMPT_OUTCOMES},
                        "latency_ms": {"type": "integer", "minimum": 0},
                        "usage": usage,
                        "cost": MONEY,
                    },
                    ["model", "outcome"],
                ),
            ),
            "served_by": {"oneOf": [ID, {"type": "null"}]},
            "provider_reported_model": {"oneOf": [NONEMPTY, {"type": "null"}]},
            "delegated_selection": {"type": "boolean"},
            "usage": usage,
            "cost": cost_block,
            "pin_after": {"oneOf": [ID, {"type": "null"}]},
            "synthesized": {"type": "boolean"},
            "result": {
                "oneOf": [
                    {"type": "null"},
                    obj(
                        {"status": {"enum": [502, 503, 504]}, "code": {"enum": RESULT_CODES}},
                        ["status", "code"],
                    ),
                ],
                "description": "null when served. Otherwise what the caller received.",
            },
            "price_stale": {
                "type": "boolean",
                "description": "A price used to settle this request is older than "
                "defaults.price_staleness_days.",
            },
            "streamed": {"type": "boolean"},
            "usage_reported": {
                "type": "boolean",
                "description": "false when a provider reported no usage for some attempt, "
                "which was then charged at its worst case",
            },
            **chain,
        },
        [
            "schema_version",
            "record_type",
            "decision_id",
            "timestamp",
            "attempts",
            "served_by",
            "cost",
            *chain_required,
        ],
    ),
)
COST = doc(
    "cost-export.schema.json",
    "Daily cost export row",
    "One row per day, tenant, model and attribution key. Mapped to FOCUS 1.5 AI model billing "
    "properties (ModelId, ModelDeveloper, ModelFamily, ModelVersion, TokenDirection, "
    "TokenCacheAction) in docs/cost-export.md. Framework section 3.5.",
    obj(
        {
            "schema_version": schema_version(),
            "date": DATE,
            "tenant": ID,
            "model_id": ID,
            "model_developer": NONEMPTY,
            "model_family": NONEMPTY,
            "model_version": NONEMPTY,
            "attribution": {"type": "object", "additionalProperties": NONEMPTY},
            "requests": {"type": "integer", "minimum": 0},
            "input_tokens": {"type": "integer", "minimum": 0},
            "output_tokens": {"type": "integer", "minimum": 0},
            "cache_read_tokens": {"type": "integer", "minimum": 0},
            "cache_write_tokens": {"type": "integer", "minimum": 0},
            "model_cost": MONEY,
            "fallback_cost": MONEY,
            "allocated_fixed_cost": MONEY,
            "allocated_people_cost": MONEY,
            "currency": CURRENCY,
        },
        [
            "schema_version",
            "date",
            "tenant",
            "model_id",
            "requests",
            "input_tokens",
            "output_tokens",
            "model_cost",
            "fallback_cost",
            "currency",
        ],
    ),
)

OUTPUTS = {
    "catalog.schema.json": CATALOG,
    "policy.schema.json": POLICY,
    "request-headers.schema.json": REQUEST,
    "decision-record.schema.json": DECISION,
    "outcome-record.schema.json": OUTCOME,
    "cost-export.schema.json": COST,
}


def render(schema: dict) -> str:
    return json.dumps(schema, indent=2, ensure_ascii=True) + "\n"


if __name__ == "__main__":
    for name, schema in OUTPUTS.items():
        (HERE / name).write_text(render(schema), encoding="utf-8")
        print("wrote", name)
