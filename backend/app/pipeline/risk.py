"""The deterministic risk classifier and the check registry (TMP-22, Issue #31; US-11, RC-18, DD-09).

Policy versions 🔒 (ARCHITECTURE.md Section 5): :data:`RISK_POLICY_VERSION` names the rules
below and :data:`CHECK_REGISTRY_VERSION` the registry. Changing a rule bumps the policy version;
adding or changing a check bumps the registry version (CLAUDE.md Section 8). Both are written
to the audit log with every classification (H10).

**Classification (RC-18).** Every validated plan, corrected or not, gets one risk class from
fixed rules over the plan. No model is involved (H1, H6). The highest applicable class wins:

- **Low:** a single-table projection, filter or row count;
- **Medium:** any other aggregation, grouping, sorting, top-N or time bucketing;
- **High:** any declared join (including one a business term brings in), two or more derived
  transformations, or a question that required semantic clarification (the user chose a meaning).

A *derived transformation* is a measure other than a plain row count (owner decision on #31:
measures only, so one measure per time bucket stays Medium, as RC-18 lists time bucketing as
Medium). A plain count (``count``, or a metric whose aggregation is ``count``) is the only
aggregation that stays Low; ``count_distinct`` is Medium (owner decision on #31).

Only a :class:`~app.pipeline.validator.ValidatedPlan` is classified. An unsupported operation
never gets here: the plan schema and the validator reject it first, whatever its risk.

**The registry (RC-18).** :data:`REGISTRY` lists each check, the classes for which it is
mandatory, and when it applies. A check is mandatory for a plan when its class is listed and
the check applies. The Medium-risk checks are built (TMP-23a, #32), and so are the High-risk
checks (TMP-23b, #33): join cardinality, reconciliation and chosen_meaning (owner decision 3 on
#33). A check listed with ``implemented`` false would be logged as not run and would not block
(owner decision on #31 and 5A on #32); none is today. Nothing here runs a check: :mod:`app.pipeline.question` runs the mandatory,
built ones.

Reasons and details hold rule names and fixed text only, never data values (H4).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal

from app.pipeline.checks.base import BaseChecksConfig, is_percentage_column, load_config
from app.pipeline.ir import AggregateMeasure, BetweenFilter, CompareFilter, MetricMeasure, RelativeDateFilter
from app.pipeline.validator import ValidatedPlan

__all__ = ["CHECK_REGISTRY_VERSION", "CheckApplicability", "REGISTRY", "RISK_CLASSES", "RISK_POLICY_VERSION",
           "RegistryEntry", "RiskAssessment", "RiskClass", "RiskRule", "classify"]

RISK_POLICY_VERSION = "risk-policy-v1"
CHECK_REGISTRY_VERSION = "check-registry-v3"  # v2: Medium checks (#32); v3: High checks and chosen_meaning (#33)

RiskClass = Literal["low", "medium", "high"]
RISK_CLASSES: tuple[RiskClass, ...] = ("low", "medium", "high")
ALL_CLASSES: frozenset[RiskClass] = frozenset(RISK_CLASSES)
MEDIUM_UP: frozenset[RiskClass] = frozenset({"medium", "high"})
HIGH_ONLY: frozenset[RiskClass] = frozenset({"high"})

_DATE_TYPES = ("DATE", "TIMESTAMP")


@dataclass(frozen=True)
class RiskRule:
    """One RC-18 rule that applied to the plan, with its class and a fixed reason."""

    rule: str
    risk_class: RiskClass
    reason: str


@dataclass(frozen=True)
class CheckApplicability:
    """One registry check for this plan: whether it applies, is mandatory, and exists yet."""

    check: str
    applicable: bool
    mandatory: bool
    implemented: bool
    detail: str
    planned_in: str | None = None


@dataclass(frozen=True)
class RiskAssessment:
    """A plan's risk class, the rules behind it and its checks, with the policy versions."""

    risk_class: RiskClass
    rules: tuple[RiskRule, ...]
    checks: tuple[CheckApplicability, ...]
    policy_version: str = RISK_POLICY_VERSION
    registry_version: str = CHECK_REGISTRY_VERSION

    @property
    def mandatory_checks(self) -> tuple[str, ...]:
        return tuple(c.check for c in self.checks if c.mandatory)

    def for_audit(self) -> dict[str, Any]:
        """The ``risk_classification`` event's fields (names and fixed text only, H4)."""
        return {"risk_class": self.risk_class, "rules": [asdict(r) for r in self.rules],
                "checks": [asdict(c) for c in self.checks], "policy_version": self.policy_version,
                "registry_version": self.registry_version}


# --- facts about the plan --------------------------------------------------------------------

@dataclass(frozen=True)
class _Facts:
    validated: ValidatedPlan
    clarified: bool
    date_columns: frozenset[tuple[str, str]]  # (table, column) typed as a date in the dataset
    checks_config: BaseChecksConfig | None

    @property
    def plan(self):
        return self.validated.plan

    def is_plain_count(self, measure: Any) -> bool:
        if isinstance(measure, AggregateMeasure):
            return measure.function == "count"
        if isinstance(measure, MetricMeasure):
            return self.validated.metrics[measure.name].aggregation == "count"
        return False  # a term counts distinct values over a join

    def derived(self) -> int:
        """Derived transformations: measures other than a plain count (owner decision on #31)."""
        return sum(1 for m in self.plan.aggregations if not self.is_plain_count(m))

    def reads_columns(self) -> bool:
        """An aggregation reads a column's values (not a plain row count)."""
        for measure in self.plan.aggregations:
            if isinstance(measure, AggregateMeasure) and measure.column is None:
                continue
            return True
        return False

    def reconcilable(self) -> bool:
        """A sum or count that groups rows or uses a join can be recounted; so can a term."""
        additive = any(
            (isinstance(m, AggregateMeasure) and m.function in ("sum", "count"))
            or (isinstance(m, MetricMeasure) and self.validated.metrics[m.name].aggregation in ("sum", "count"))
            for m in self.plan.aggregations)
        grouped = bool(self.plan.group_by) or self.plan.time_bucket is not None
        return (additive and (grouped or bool(self.validated.joins))) or bool(self.validated.terms)

    def date_filtered(self) -> bool:
        for f in self.plan.filters:
            if isinstance(f, RelativeDateFilter):
                return True
            if isinstance(f, (CompareFilter, BetweenFilter)) and (f.column.table, f.column.column) in self.date_columns:
                return True
        return False

    def percentage_read(self) -> bool:
        if self.checks_config is None:
            return False
        names = [ref.column for ref in self.plan.columns]
        names += [m.column.column for m in self.plan.aggregations
                  if isinstance(m, AggregateMeasure) and m.column is not None
                  and m.function in ("avg", "min", "max")]
        return any(is_percentage_column(name, self.checks_config) for name in names)


# --- classification --------------------------------------------------------------------------

def _rules(facts: _Facts) -> list[RiskRule]:
    plan, rules = facts.plan, []
    # High
    if facts.validated.joins:
        rules.append(RiskRule("declared_join", "high", "The plan combines tables through a declared join."))
    if facts.derived() >= 2:
        rules.append(RiskRule("derived_transformations", "high",
                              "The plan computes more than one derived measure."))
    if facts.clarified:
        rules.append(RiskRule("clarification", "high",
                              "The question had more than one meaning and needed clarification."))
    # Medium
    if any(not facts.is_plain_count(m) for m in plan.aggregations):
        rules.append(RiskRule("aggregation", "medium", "The plan aggregates values other than a row count."))
    if plan.group_by:
        rules.append(RiskRule("grouping", "medium", "The plan groups rows."))
    if plan.order_by:
        rules.append(RiskRule("sorting", "medium", "The plan sorts the result."))
    if plan.limit is not None:
        rules.append(RiskRule("top_n", "medium", "The plan keeps only the top rows."))
    if plan.time_bucket is not None:
        rules.append(RiskRule("time_bucketing", "medium", "The plan groups dates into periods."))
    # Low: what remains is a single-table projection, filter or count.
    if not rules:
        if plan.aggregations:
            rules.append(RiskRule("single_table_count", "low", "The plan counts rows of one table."))
        else:
            rules.append(RiskRule("single_table_projection", "low",
                                  "The plan lists or filters rows of one table."))
    return rules


def _highest(rules: Sequence[RiskRule]) -> RiskClass:
    return max((r.risk_class for r in rules), key=RISK_CLASSES.index)


# --- the registry ----------------------------------------------------------------------------

Applies = Callable[[_Facts], tuple[bool, str]]


def _always(_: _Facts) -> tuple[bool, str]:
    return True, "Applies to every plan."


def _when(test: Callable[[_Facts], bool], yes: str, no: str) -> Applies:
    def applies(facts: _Facts) -> tuple[bool, str]:
        return (True, yes) if test(facts) else (False, no)
    return applies


@dataclass(frozen=True)
class RegistryEntry:
    """One check: the classes for which it is mandatory (when it applies) and when it applies."""

    check: str
    classes: frozenset[RiskClass]
    applies: Applies
    implemented: bool
    planned_in: str | None = None


REGISTRY: tuple[RegistryEntry, ...] = (
    # Every class (RC-18): schema/term validation, read-only safety, execution limits, result checks.
    RegistryEntry("schema_validation", ALL_CLASSES, _always, implemented=True),
    RegistryEntry("read_only_safety", ALL_CLASSES, _always, implemented=True),
    RegistryEntry("execution_limits", ALL_CLASSES, _always, implemented=True),
    RegistryEntry("empty_result", ALL_CLASSES, _always, implemented=True),
    RegistryEntry("impossible_percentage", ALL_CLASSES,
                  _when(_Facts.percentage_read, "Applies: the plan reads a percentage column.",
                        "Not applicable: no percentage column is read."), implemented=True),
    RegistryEntry("row_multiplication", ALL_CLASSES,
                  _when(lambda f: bool(f.validated.joins), "Applies: the plan uses a declared join.",
                        "Not applicable: the plan uses no join."), implemented=True),
    # Medium adds (RC-18), as applicable. Built in TMP-23a (#32).
    RegistryEntry("aggregate_type", MEDIUM_UP,
                  _when(lambda f: bool(f.plan.aggregations), "Applies: the plan aggregates.",
                        "Not applicable: the plan has no aggregation."),
                  implemented=True),
    RegistryEntry("null_handling", MEDIUM_UP,
                  _when(lambda f: f.reads_columns() or bool(f.plan.group_by) or f.plan.time_bucket is not None
                        or bool(f.plan.filters),
                        "Applies: the plan measures, groups or filters by column values.",
                        "Not applicable: no column values are measured, grouped or filtered."),
                  implemented=True),
    RegistryEntry("grouping_grain", MEDIUM_UP,
                  _when(lambda f: bool(f.plan.group_by) or f.plan.time_bucket is not None,
                        "Applies: the plan groups rows.", "Not applicable: the plan does not group rows."),
                  implemented=True),
    RegistryEntry("date_boundary", MEDIUM_UP,
                  _when(lambda f: f.date_filtered() or f.plan.time_bucket is not None,
                        "Applies: the plan filters or groups by dates.",
                        "Not applicable: the plan uses no date range or period."),
                  implemented=True),
    # High adds (RC-18). Built in TMP-23b (#33).
    RegistryEntry("join_cardinality", HIGH_ONLY,
                  _when(lambda f: bool(f.validated.joins), "Applies: the plan uses a declared join.",
                        "Not applicable: the plan uses no join."),
                  implemented=True),
    RegistryEntry("reconciliation", HIGH_ONLY,
                  _when(_Facts.reconcilable,
                        "Applies: a sum or count that groups rows or uses a join, or a term, is recounted "
                        "independently.",
                        "Not applicable: no sum or count with groups or a join, and no term, to recount."),
                  implemented=True),
    # Added in TMP-23b (#33, owner decision 3): the High trigger "the question needed clarification".
    RegistryEntry("chosen_meaning", HIGH_ONLY,
                  _when(lambda f: f.clarified, "Applies: the user chose a meaning on the Clarify screen.",
                        "Not applicable: no meaning was chosen."),
                  implemented=True),
)


def _applicability(entry: RegistryEntry, facts: _Facts, risk_class: RiskClass) -> CheckApplicability:
    applicable, detail = entry.applies(facts)
    return CheckApplicability(entry.check, applicable, applicable and risk_class in entry.classes,
                              entry.implemented, detail, entry.planned_in)


# --- entry point -----------------------------------------------------------------------------

def classify(validated: ValidatedPlan, *, clarified: bool = False, tables: Sequence[Any] = (),
             checks_config: BaseChecksConfig | None = None) -> RiskAssessment:
    """The plan's RC-18 risk class, the rules behind it, and its registry checks.

    ``clarified`` is true when the user chose a meaning on the Clarify screen. ``tables`` are the
    active dataset's table profiles, used only for column types (which filters are date ranges).
    Raises ``TypeError`` for anything but a validated plan: unsupported plans never get a class.
    """
    if not isinstance(validated, ValidatedPlan):
        raise TypeError(f"Only a ValidatedPlan is classified, not {type(validated).__name__}.")
    dates = frozenset((t.name, c.name) for t in tables for c in t.columns
                      if c.type.upper().startswith(_DATE_TYPES))
    facts = _Facts(validated, clarified, dates, checks_config if checks_config is not None else load_config())
    rules = _rules(facts)
    risk_class = _highest(rules)
    checks = tuple(_applicability(entry, facts, risk_class) for entry in REGISTRY)
    return RiskAssessment(risk_class, tuple(rules), checks)
