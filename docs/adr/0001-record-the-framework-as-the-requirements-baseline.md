# ADR 0001: Record framework v1.0 as the requirements baseline

- Status: Accepted
- Date: 2026-12-13
- Framework: v1.1

## Context

The project needed a requirements baseline before any code, so that each build batch could be accepted against something fixed. The framework went through three rounds of independent review before acceptance (docs/design/review-history.md).

## Decision

`docs/framework.md` is the single normative source for this repository. The README and other docs summarize it and link to its sections, and never restate a rule. A change to a requirement needs an ADR and a framework version bump, and earlier versions are kept under `docs/framework/versions/`. The accepted v1.0 text is tagged `framework-v1.0`.

## Alternatives considered

Splitting the framework into many shorter normative documents was rejected, because rules restated in several places drift. Writing requirements as issues was rejected, because issues do not version as a set.

## Consequences

Gain: One place to check any rule, and a history of every change to it.

Cost: The framework is long, about 11,600 words. Shorter docs carry the reading load, and they must not drift into restating rules.
