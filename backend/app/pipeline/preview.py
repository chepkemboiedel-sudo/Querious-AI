"""The capability and risk preview, shown before the answer query runs (TMP-26, Issue #36).

US-07, US-11, RC-18, RC-20; H1, H9; POLICY P-4, E-1. After a plan passes the validator and
capability gate and has been classified, the browser is told what the plan will do (its
supported operations), its risk class, a short reason, and the extra checks that class adds.
It is built from the validated plan and the risk assessment by fixed templates (no model call),
and holds no SQL, no values from the data and no promise of accuracy or speed. Nothing waits
for the user: the query runs straight after (RC-20, "do not promise accuracy or latency").
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.pipeline.evidence import CHECK_LABELS
from app.pipeline.risk import RiskAssessment
from app.pipeline.validator import ValidatedPlan

__all__ = ["Preview", "build_preview"]

_RISK_LABELS = {"low": "Low", "medium": "Medium", "high": "High"}
_FUNCTIONS = {"sum": "total", "avg": "average", "min": "minimum", "max": "maximum", "count": "count",
              "count_distinct": "distinct count"}
_UNITS = {"day": "day", "week": "week", "month": "month", "quarter": "quarter", "year": "year"}
#: The checks every plan gets; the preview lists only what its class adds (RC-18).
_EVERY_PLAN = frozenset({"schema_validation", "read_only_safety", "execution_limits", "empty_result",
                         "impossible_percentage", "row_multiplication"})


@dataclass(frozen=True)
class Preview:
    """What the checked plan will do, before it runs. Fixed text and names only."""

    attempt: int
    operations: tuple[str, ...]
    risk_class: str
    risk_label: str
    reason: str
    extra_checks: tuple[str, ...]

    def for_api(self) -> dict[str, Any]:
        return {"attempt": self.attempt, "operations": list(self.operations), "risk_class": self.risk_class,
                "risk_label": self.risk_label, "reason": self.reason, "extra_checks": list(self.extra_checks)}


def _operations(validated: ValidatedPlan) -> tuple[str, ...]:
    plan, ops = validated.plan, []
    for measure in plan.aggregations:
        if measure.kind == "aggregate":
            ops.append(_FUNCTIONS[measure.function])
        else:  # a steward-defined term or metric (H8)
            ops.append(f"business {'term' if measure.kind == 'term' else 'metric'} “{measure.name}”")
    if plan.group_by:
        ops.append("grouping by " + ", ".join(c.column for c in plan.group_by))
    if plan.time_bucket is not None:
        ops.append(f"{_UNITS[plan.time_bucket.unit]} buckets")
    if plan.filters:
        ops.append("filter" if len(plan.filters) == 1 else "filters")
    if plan.limit is not None:
        ops.append(f"top {plan.limit}")
    elif plan.order_by:
        ops.append("sorting")
    if plan.joins:
        ops.append("declared join")
    if not ops:
        ops.append("list rows")
    return tuple(dict.fromkeys(ops))


def build_preview(validated: ValidatedPlan, risk: RiskAssessment, attempt: int) -> Preview:
    """The preview for one attempt's checked plan. A corrected plan gets a new preview."""
    reasons = [r.reason for r in risk.rules if r.risk_class == risk.risk_class]
    extra = tuple(CHECK_LABELS.get(c.check, c.check) for c in risk.checks
                  if c.mandatory and c.check not in _EVERY_PLAN)
    return Preview(attempt=attempt, operations=_operations(validated), risk_class=risk.risk_class,
                   risk_label=_RISK_LABELS[risk.risk_class], reason=" ".join(reasons), extra_checks=extra)
