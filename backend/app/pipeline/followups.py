"""Up to three schema-validated follow-up questions after an answer (TMP-32, Issue #41).

US-10, RC-21; H1, H4, H8, H9; POLICY P-6. The follow-ups come from fixed templates over the final
validated plan, the dataset's columns and the declared joins: no model call. Each template builds
a plan, and only a plan that passes :func:`~app.pipeline.validator.validate_plan` (every column,
term, join and operation) is shown. If none passes, none is shown. A follow-up is only a question:
selecting one asks it as a new question, through clarification, validation, compilation, execution
and checks. The text describes what was found, never why, and never the future.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from app.pipeline.ir import parse_plan
from app.pipeline.validator import PlanValidationError, ValidatedPlan, validate_plan

__all__ = ["FollowUp", "MAX_FOLLOW_UPS", "build_follow_ups"]

#: At most three suggestions (RC-21, US-10).
MAX_FOLLOW_UPS = 3
TOP_N = 5

_NUMERIC = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER",
            "UBIGINT", "DOUBLE", "FLOAT", "REAL", "DECIMAL")
_DATES = ("DATE", "TIMESTAMP")
_FUNCTIONS = {"sum": "total {col}", "avg": "average {col}", "min": "lowest {col}", "max": "highest {col}",
              "count": "number of {col} values", "count_distinct": "number of distinct {col} values"}


@dataclass(frozen=True)
class FollowUp:
    """One suggestion: the question text and what it uses (``basis``). Names only, no values."""

    question: str
    basis: str

    def for_api(self) -> dict[str, str]:
        return {"question": self.question, "basis": self.basis}


def _words(name: str) -> str:
    return name.replace("_", " ")


def _is_id(name: str) -> bool:
    lowered = name.lower()
    return lowered == "id" or lowered.endswith("_id")


def _measure_text(validated: ValidatedPlan, measure: Any) -> str | None:
    if measure.kind == "aggregate":
        if measure.column is None:
            return f"number of {_words(validated.plan.source_table)}"
        if measure.function == "count_distinct" and _is_id(measure.column.column):
            return f"number of {_words(measure.column.table)}"
        return _FUNCTIONS[measure.function].format(col=_words(measure.column.column))
    if measure.kind == "term":
        return f"“{validated.terms[measure.name].name}” count"
    metric = validated.metrics.get(measure.name)
    return f"“{metric.name}”" if metric is not None else None


def _measure_basis(validated: ValidatedPlan, measure: Any) -> list[str]:
    if measure.kind == "aggregate":
        return [f"{measure.column.table}.{measure.column.column}"] if measure.column is not None else []
    return [f"“{measure.name}”"]


def _reachable(validated: ValidatedPlan, tables: list[Any], semantic: Any) -> dict[str, str | None]:
    """Each table the source table can use: itself (no join), or one declared join away (H8)."""
    source = validated.plan.source_table
    known = {t.name for t in tables}
    reachable: dict[str, str | None] = {source: None}
    for join in getattr(semantic.section, "joins", []) or []:
        left, right = join.left.split(".")[0], join.right.split(".")[0]
        other = right if left == source else left if right == source else None
        if other is not None and other in known and other not in reachable:
            reachable[other] = join.name
    return reachable


def _is_label(name: str) -> bool:
    """A name or label column: one value per row, so grouping by it is not a useful follow-up."""
    lowered = name.lower()
    return lowered == "name" or lowered.endswith("_name") or lowered.endswith(" name")


def _columns(tables: list[Any], table: str, kinds: tuple[str, ...]) -> list[str]:
    for profile in tables:
        if profile.name == table:
            return [c.name for c in profile.columns
                    if c.type.upper().startswith(kinds) and not _is_id(c.name) and not _is_label(c.name)]
    return []


def _candidates(validated: ValidatedPlan, tables: list[Any], semantic: Any) -> list[tuple[str, list[str], dict]]:
    plan = validated.plan
    if len(plan.aggregations) != 1:
        return []  # the templates keep one measure; a several-measure answer gets none
    measure = plan.aggregations[0]
    what = _measure_text(validated, measure)
    if what is None:
        return []
    base = {"ir_version": 1, "source_table": plan.source_table,
            "aggregations": [measure.model_dump(mode="json", exclude_none=True)]}
    basis = _measure_basis(validated, measure)
    grouped = {(c.table, c.column) for c in plan.group_by}
    found: list[tuple[str, list[str], dict]] = []

    # 1. The same measure by another category (same table, or one declared join away).
    for table, join in _reachable(validated, tables, semantic).items():
        for column in _columns(tables, table, ("VARCHAR",)):
            if (table, column) in grouped or any(c.column == column for c in plan.group_by):
                continue
            ref = {"table": table, "column": column}
            candidate = {**copy.deepcopy(base), "columns": [ref], "group_by": [ref]}
            if join is not None:
                candidate["joins"] = [join]
            found.append((f"What is the {what} by {_words(column)}?", basis + [f"{table}.{column}"], candidate))
            break
        if len(found) >= 1:
            break

    # 2. The same measure by month, when the source table has a date column.
    if plan.time_bucket is None:
        for column in _columns(tables, plan.source_table, _DATES):
            ref = {"table": plan.source_table, "column": column}
            candidate = {**copy.deepcopy(base),
                         "time_bucket": {"column": ref, "unit": "month", "alias": f"{column} month"}}
            found.append((f"What is the {what} by month of {_words(column)}?",
                          basis + [f"{plan.source_table}.{column}"], candidate))
            break

    # 3. The top groups, when the answer was grouped but not ranked.
    if plan.group_by and plan.limit is None and not plan.order_by:
        groups = [c.model_dump(mode="json") for c in plan.group_by]
        candidate = {**copy.deepcopy(base), "columns": groups, "group_by": groups,
                     "order_by": [{"alias": measure.alias, "direction": "desc"}], "limit": TOP_N}
        if plan.joins:
            candidate["joins"] = list(plan.joins)
        names = " and ".join(_words(c.column) for c in plan.group_by)
        found.append((f"Which {TOP_N} {names} values have the highest {what}?",
                      basis + [f"{c.table}.{c.column}" for c in plan.group_by], candidate))
    return found


def build_follow_ups(validated: ValidatedPlan, tables: list[Any], semantic: Any,
                     question: str | None = None) -> tuple[FollowUp, ...]:
    """At most three follow-ups whose plans pass the validator. Empty when none does."""
    shown: list[FollowUp] = []
    for text, basis, candidate in _candidates(validated, tables, semantic):
        try:
            validate_plan(parse_plan(candidate), tables, semantic)
        except (PlanValidationError, ValueError):
            continue  # a template that does not fit this dataset is never shown
        if question is not None and text.strip().lower() == question.strip().lower():
            continue
        if any(f.question == text for f in shown):
            continue
        shown.append(FollowUp(text, " · ".join(dict.fromkeys(basis))))
        if len(shown) == MAX_FOLLOW_UPS:
            break
    return tuple(shown)
