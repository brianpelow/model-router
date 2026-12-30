# Walkthrough: write a routing policy from the docs alone

Thank you for doing this. It is the release gate for R1, the policy library and CLI. We want to know whether an engineer who has never seen this project can write a working routing policy for a case of their own using only the published docs. Where you get stuck is the most useful thing you can tell us, so please write it down as it happens.

Plan on two to four hours. Stop at one working day (eight hours of working time) whether or not you are finished, and report what you have.

## What we are testing

The gate passes when at least two volunteers each:

1. write a catalog and a policy for their own case, using only the sources listed below, and
2. reach a policy that `router lint` reports with 0 errors, within one working day.

We also want to learn whether `router explain` routes your requests the way you expected, and whether a reviewer could approve the policy you wrote. Neither of those decides the gate, but both decide what we fix before release.

You are testing the docs, not your own skill. If you cannot finish, that is a finding, and it is exactly what we need to hear.

## Ground rules

- **Use only these sources:** `README.md`, `docs/concept.md`, `docs/framework.md` (section 3 and Appendices A and B are the core), the files in `examples/`, the JSON Schemas in `schema/`, the fixture template in this guide, and `uv run router <command> --help`.
- **Do not read `src/` or `tests/`.** The point is whether the docs stand on their own.
- **Do not ask the maintainer or anyone else for help during the attempt,** and do not use an AI assistant to write the policy. If you do either, it is fine, but say so in your report, along with what you asked.
- **Keep it generic.** Invent tenant and model names. Use public list prices with their source and date, or made-up prices. Leave out real organization names, internal model contracts, negotiated prices and any real data.
- **Time it.** Note when you start and stop, and leave out breaks.

## Before you start

You need Git, Python 3.11 or later and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/brianpelow/model-router
cd model-router
uv sync
uv run router test --policy tests/golden/policy.yaml --catalog tests/golden/catalog.yaml tests/golden/fixtures.yaml
```

The last command should end with `37 of 37 expectations passed`. That only confirms the install; it is the one time you touch `tests/`. Start your clock after it passes.

Work in a folder of your own, for example `my-walkthrough/` at the top of the clone.

## The steps

### 1. Describe your case (about 10 minutes)

Write three to five sentences: which teams or applications send requests, what kinds of data they handle, what tasks they ask for, and which models you would want to choose between. A real situation from your work is best, described in generic terms. You will paste this into your report.

### 2. Write the catalog (`catalog.yaml`)

The catalog lists the models a policy may choose from. It must include:

- at least three models, from at least two providers;
- for each model, a price with its source and effective date, the data classes it may receive, its residency, its context window, its capabilities and a quality tier (`unevaluated` is allowed).

Field definitions are in framework section 3.1 and Appendix A. `examples/basic/catalog.yaml` shows a complete entry.

### 3. Write the policy (`policy.yaml`)

The policy says who may route what, where, and at what cost. It must include:

- at least two tenants with different entitlements, for example one that may send confidential data and one that may not;
- at least one budget;
- at least three rules plus the required catch-all rule;
- at least two different ranking strategies;
- at least one constraint, such as a cost ceiling or a minimum quality tier;
- fallback settings on at least one rule.

Field definitions are in framework section 3.2 and Appendix A. `examples/basic/policy.yaml` is the smallest complete policy.

### 4. Lint until clean

```bash
uv run router lint --policy my-walkthrough/policy.yaml --catalog my-walkthrough/catalog.yaml
```

Repeat until it reports `0 error(s)`. Warnings are allowed; note any you disagree with. **Record the time you first reach 0 errors.** This is the number the gate measures.

For every error, note whether the message told you what to change. An error you had to work out for yourself is a finding.

### 5. Check five requests with `explain`

Before running each one, write down what you expect: which rule matches, which models are ranked and in what order, or which refusal code comes back. Then run it. For example:

```bash
uv run router explain --policy my-walkthrough/policy.yaml --catalog my-walkthrough/catalog.yaml \
  --tenant <tenant-id> --task <task> --data-class <class> \
  --input-tokens 2000 --max-tokens 500
```

Include at least one request you expect to be refused, such as a tenant asking for a task or data class outside its entitlement. Note each case where the result differed from your expectation, and whether the output made the reason clear.

### 6. Turn your expectations into tests

Save this as `my-walkthrough/expectations.yaml` and adapt it to your policy, with one entry for each of your five requests. The `id` must be `GF-` followed by two digits. An `expect` block lists only the fields you want checked.

```yaml
defaults:
  state: {clock: "2026-12-30T12:00:00Z", budget_remaining: 50.0}
fixtures:
  - id: GF-01
    title: Support chat goes to the cheapest eligible model
    requirements: [walkthrough]
    request:
      tenant: support-bot
      headers: {X-Route-Task: chat, X-Route-Data-Class: internal}
      estimated_input_tokens: 2000
      max_tokens: 500
    expect:
      rule_id: chat-cheap
      ranked: [fast-cheap, mid]
  - id: GF-02
    title: Support bot may not send code tasks
    requirements: [walkthrough]
    request:
      tenant: support-bot
      headers: {X-Route-Task: code, X-Route-Data-Class: internal}
      estimated_input_tokens: 2000
    expect:
      refusal: {status: 400, code: E_ENTITLEMENT}
```

```bash
uv run router test --policy my-walkthrough/policy.yaml --catalog my-walkthrough/catalog.yaml \
  my-walkthrough/expectations.yaml
```

### 7. Make one change and classify it

Copy your policy to `policy-v2.yaml` and make one change a reviewer would care about, such as raising a tenant's data class ceiling or adding a model to a rule. Then:

```bash
uv run router diff --policy my-walkthrough/policy-v2.yaml --catalog my-walkthrough/catalog.yaml \
  --old-policy my-walkthrough/policy.yaml --old-catalog my-walkthrough/catalog.yaml
```

Note whether the classification (narrowing, neutral or widening) matched what you would expect a reviewer to call it.

### 8. Stop the clock and report

Open a [Walkthrough volunteer issue](https://github.com/brianpelow/model-router/issues/new?template=walkthrough.yml) and fill in every field. Paste your catalog, policy and expectations into it. They contain nothing real, so they are safe to share publicly.

## What we most want to hear

- **The first place you got stuck,** with the document and section you were reading, and what would have unblocked you.
- **Any field whose meaning you had to guess.**
- **Any lint error that did not tell you how to fix it.**
- **Any routing result that surprised you,** even if you later understood why.
- **Whether you would approve your own policy as a reviewer,** and what you would need to see first.

## What happens next

The maintainer reads every report within a week and replies on the issue. Doc gaps are fixed in the docs. A change to the schema or the framework goes through an architecture decision record, the same way every design decision in this project does. Your issue is linked to the fix, and the ROADMAP records the date the gate passed or failed.
