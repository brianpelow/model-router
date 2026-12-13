"""Loads policy and catalog, keeping the last known good (framework sections 5.2 and 6.3).

A new configuration is checked the way CI checks it: schemas, every lint error, and the
loaders. If any check fails, the active configuration stays in place and an alarm fires.
Findings that only say time has passed (a stale price, an observe-mode review date, an
old evaluation) are not reasons to reject at load: CI catches them before deployment,
and at runtime the router serves and flags them (ADR 0014, item 10).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from .evidence import ConfigRef, doc_hash
from .lint import lint
from .model import Catalog, ConfigError, Policy

TIME_DEPENDENT = frozenset({"LINT-PRICE-STALE", "LINT-OBSERVE-REVIEW", "LINT-EVAL-STALE"})


@dataclass(frozen=True)
class ActiveConfig:
    policy: Policy
    catalog: Catalog
    ref: ConfigRef
    policy_doc: dict
    catalog_doc: dict


class ConfigLoader:
    def __init__(
        self,
        policy_schema: dict,
        catalog_schema: dict,
        alarm: Callable[[str, str], None] = lambda name, detail: None,
    ):
        self._schemas = (policy_schema, catalog_schema)
        self._alarm = alarm
        self._lock = threading.Lock()
        self.active: ActiveConfig | None = None

    def check(self, policy_doc: dict, catalog_doc: dict, today: date) -> list[str]:
        """Every reason this configuration may not be loaded. Empty means it may."""
        findings = lint(policy_doc, catalog_doc, today, *self._schemas)
        problems = [
            str(f) for f in findings if f.severity == "error" and f.rule not in TIME_DEPENDENT
        ]
        if problems:
            return problems
        try:
            Policy.from_dict(policy_doc)
            Catalog.from_dict(catalog_doc)
        except (ConfigError, KeyError, TypeError, ValueError) as exc:
            return [f"load failed: {exc}"]
        return []

    def load(
        self,
        policy_doc: dict,
        catalog_doc: dict,
        today: date,
        commit: str,
        pull_request: str | None = None,
        approvers: tuple[str, ...] = (),
    ) -> bool:
        """Activate the configuration if it passes every check. Returns whether it did."""
        problems = self.check(policy_doc, catalog_doc, today)
        if problems:
            self._alarm("config_rejected", "; ".join(problems[:5]))
            return False
        ref = ConfigRef(doc_hash(policy_doc), doc_hash(catalog_doc), commit, pull_request,
                        tuple(approvers))  # fmt: skip
        with self._lock:
            self.active = ActiveConfig(
                Policy.from_dict(policy_doc), Catalog.from_dict(catalog_doc), ref, policy_doc,
                catalog_doc,
            )  # fmt: skip
        return True
