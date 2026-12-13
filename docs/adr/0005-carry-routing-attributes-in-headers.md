# ADR 0005: Carry routing attributes in headers

- Status: Accepted
- Date: 2026-12-13
- Framework: v1.1

## Context

Callers must pass task type, data class, session and custom attributes.

## Decision

Routing attributes travel in `X-Route-*` headers. Request bodies stay standard and provider-neutral.

## Alternatives considered

Body extension fields were rejected because stock SDKs may strip or reject unknown fields and because they couple the body to this router.

## Consequences

Gain: Bodies stay provider-neutral and work with stock SDKs through `default_headers`.

Cost: Callers must configure default headers to get differentiated routing.
