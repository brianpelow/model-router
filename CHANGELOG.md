# Changelog

All notable changes to this project are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and releases will follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Batch 1 contracts: JSON Schemas for the catalog, policy, request headers, decision and outcome records and cost export, generated from `schema/_build.py`; illustrative examples; 37 golden decision fixtures written before any engine code; a requirements register of 122 IDs; `AGENTS.md`; ADRs 0001 to 0010; the FOCUS 1.5 mapping; a lint and test job in CI.
- Framework v1.0, the accepted requirements baseline, tagged `framework-v1.0`, and its review history.
- README and ROADMAP.
- Security policy, contributing guide, code of conduct, support guide and citation file.
- Issue forms, pull request template, code owners, Dependabot, and CI and security workflows with actions pinned to commit SHAs.

### Changed

- Framework v1.1 folds in ADR 0010: fifteen clarifications found while writing the golden fixtures, including two new refusal codes (`E_ENTITLEMENT`, `E_UNDECLARED_ATTRIBUTE`). v1.0 is kept in `docs/framework/versions/`.
