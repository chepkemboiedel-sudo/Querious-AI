"""Plan validator and capability gate (TMP-10; RC-02, RC-05, RC-20, US-07, US-12; H2, H5, H8).

Sits between the planner and the compiler (SDD Figure 1). A plan moves on only if it fits

- the IR schema (``app.pipeline.ir``; a raw dict or JSON text is parsed here first),
- the active dataset's schema profile: every table and column name must match a real one
  **exactly**, case included (owner decision on #8, option b: names are plain data, so
  ``Amount (USD)`` is accepted and a SQL-looking name is only ever compared, never run),
- the active dataset's section of ``semantic_layer.yaml``: every join, term and metric must
  be declared there, by its exact name. A dataset with no section has none (H8, AR-6),
- the capability gate: operations the pipeline cannot run correctly, such as a sum over a
  text column, stop here with a reason (RC-20, US-07).

A pass returns a :class:`ValidatedPlan`. It can only be made by :func:`validate_plan`, and
the compiler (TMP-11) accepts nothing else: it calls :func:`require_validated` first. The
validated plan carries the steward's definitions of the terms, metrics and joins it uses,
so the compiler reads what ``semantic_layer.yaml`` says, never what a model assumed (US-12).

A failure raises :class:`PlanValidationError`. Its ``issues`` name the field, a stable
``code``, the item (table, column, join, term or metric name) and the problem. Messages are
built from names and types only, never from filter values, so they can be sent back to the
planner as they are (H4, TMP-19).

The validator only reads the stored schema profile and the loaded semantic-layer section.
It opens no database, executes nothing and calls no model.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict

from app.pipeline.ir import (
    AggregateMeasure,
    BetweenFilter,
    ColumnRef,
    CompareFilter,
    InFilter,
    MetricMeasure,
    PlanSchemaError,
    QueryPlan,
    RelativeDateFilter,
    TermMeasure,
    parse_plan,
    parse_plan_json,
)
from app.pipeline.schema_profile import TableProfile
from app.semantic.loader import DATE_TYPES, NUMERIC_PREFIXES, ActiveSemanticLayer
from app.semantic.schema import Join, Metric, Term, split_ref

IssueCode = Literal[
    "invalid_plan",           # the IR schema rejected the plan
    "unknown_table",          # no table with exactly this name
    "unknown_column",         # no column with exactly this name in that table
    "table_not_joined",       # a table is used without a declared join that brings it in
    "undeclared_join",        # the join is not declared for this dataset (H8)
    "join_not_connected",     # a declared join that does not connect to the tables in use
    "unknown_term",           # the term is not declared for this dataset (H8)
    "unknown_metric",         # the metric is not declared for this dataset (H8)
    "term_not_connected",     # the term's tables do not connect to the tables in use
    "unsupported_operation",  # the capability gate (RC-20)
]


class ValidationIssue(BaseModel):
    """One reason a plan was refused. ``item`` is the name the problem is about, if any."""

    model_config = ConfigDict(frozen=True)

    field: str
    code: IssueCode
    item: str | None = None
    problem: str


class PlanValidationError(ValueError):
    """The plan did not pass. ``issues`` lists every problem found, in plan order."""

    def __init__(self, issues: list[ValidationIssue]):
        self.issues = issues
        super().__init__("; ".join(f"{i.field}: {i.problem}" for i in issues) or "invalid plan")

    def for_planner(self) -> list[dict[str, Any]]:
        """The issues as plain JSON data, to send back to the planner (TMP-19)."""
        return [issue.model_dump() for issue in self.issues]


_CONSTRUCT = object()  # only validate_plan holds this, so only it can make a ValidatedPlan


@dataclass(frozen=True)
class ValidatedPlan:
    """A plan that passed validation, with the steward definitions it uses.

    ``joins``, ``terms`` and ``metrics`` map the plan's names to the declarations in
    ``semantic_layer.yaml``. ``semantic_version`` is the version of that section, for the
    audit record. Made only by :func:`validate_plan`.
    """

    plan: QueryPlan
    joins: dict[str, Join]
    terms: dict[str, Term]
    metrics: dict[str, Metric]
    semantic_version: str
    _token: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._token is not _CONSTRUCT:
            raise TypeError("A ValidatedPlan is made only by validate_plan().")


def require_validated(plan: object) -> ValidatedPlan:
    """The compiler's entry check: anything but a :class:`ValidatedPlan` is refused."""
    if not isinstance(plan, ValidatedPlan):
        raise TypeError(
            f"The compiler accepts only a ValidatedPlan, not {type(plan).__name__}. "
            "Run validate_plan() first."
        )
    return plan


# --- the validator -----------------------------------------------------------------------

def validate_plan(
    plan: QueryPlan | dict[str, Any] | str | bytes,
    tables: list[TableProfile],
    semantic: ActiveSemanticLayer,
) -> ValidatedPlan:
    """Validate ``plan`` against the active dataset's schema profile and semantic layer.

    Returns a :class:`ValidatedPlan` or raises :class:`PlanValidationError`.
    """
    plan = _parse(plan)
    check = _Check(plan, tables, semantic)
    check.run()
    if check.issues:
        raise PlanValidationError(check.issues)
    return ValidatedPlan(
        plan=plan,
        joins=check.used_joins,
        terms=check.used_terms,
        metrics=check.used_metrics,
        semantic_version=semantic.version,
        _token=_CONSTRUCT,
    )


def _parse(plan: QueryPlan | dict[str, Any] | str | bytes) -> QueryPlan:
    if isinstance(plan, QueryPlan):
        return plan
    try:
        return parse_plan_json(plan) if isinstance(plan, (str, bytes)) else parse_plan(plan)
    except PlanSchemaError as exc:
        raise PlanValidationError(
            [ValidationIssue(field=i.field, code="invalid_plan", problem=i.problem) for i in exc.issues]
        ) from None


class _Check:
    """One validation run. Collects every issue instead of stopping at the first.

    Name issues come first, in plan order, then capability-gate issues.
    """

    def __init__(self, plan: QueryPlan, tables: list[TableProfile], semantic: ActiveSemanticLayer):
        self.plan = plan
        self.section = semantic.section
        self.has_section = bool(self.section.joins or self.section.terms or self.section.metrics)
        # Exact names, case included: the plan must name what the profile holds.
        self.schema: dict[str, dict[str, str]] = {
            t.name: {c.name: c.type for c in t.columns} for t in tables
        }
        # The steward's refs were checked without regard to case when the section was loaded;
        # map them to the real table names.
        self._real_table = {name.casefold(): name for name in self.schema}
        self.issues: list[ValidationIssue] = []
        self.reachable: set[str] = set()
        self.used_joins: dict[str, Join] = {}
        self.used_terms: dict[str, Term] = {}
        self.used_metrics: dict[str, Metric] = {}

    def add(self, field: str, code: IssueCode, problem: str, item: str | None = None) -> None:
        issue = ValidationIssue(field=field, code=code, item=item, problem=problem)
        if issue not in self.issues:
            self.issues.append(issue)

    def run(self) -> None:
        self._source()
        self._joins()
        self._measures()
        for index, ref in enumerate(self.plan.columns):
            self.column_type(f"columns.{index}", ref)
        for index, flt in enumerate(self.plan.filters):
            self.column_type(f"filters.{index}.column", flt.column)
        for index, ref in enumerate(self.plan.group_by):
            self.column_type(f"group_by.{index}", ref)
        if self.plan.time_bucket is not None:
            self.column_type("time_bucket.column", self.plan.time_bucket.column)
        for index, sort in enumerate(self.plan.order_by):
            if sort.column is not None:
                self.column_type(f"order_by.{index}.column", sort.column)
        for rule in CAPABILITY_RULES:
            rule(self)

    # --- tables and joins ----------------------------------------------------------

    def _source(self) -> None:
        name = self.plan.source_table
        if name in self.schema:
            self.reachable.add(name)
        else:
            self.add("source_table", "unknown_table",
                     f"there is no table named '{name}' in this dataset", name)

    def _joins(self) -> None:
        declared = {j.name: j for j in self.section.joins}
        for index, name in enumerate(self.plan.joins):
            where = f"joins.{index}"
            join = declared.get(name)
            if join is None:
                self.add(where, "undeclared_join", _undeclared("join", name, self.has_section), name)
                continue
            self.used_joins[name] = join
            left, right = (self._steward_table(join.left), self._steward_table(join.right))
            if left in self.reachable or right in self.reachable:
                self.reachable.update({left, right})
            else:
                self.add(where, "join_not_connected",
                         f"the join '{name}' connects '{left}' and '{right}', and neither is the "
                         "source table or brought in by an earlier join", name)

    def _steward_table(self, ref: str) -> str:
        table = split_ref(ref)[0]
        return self._real_table.get(table.casefold(), table)

    # --- columns -------------------------------------------------------------------

    def column_type(self, where: str, ref: ColumnRef) -> str | None:
        """The column's type, or ``None`` after recording why the reference is invalid."""
        if ref.table not in self.schema:
            self.add(f"{where}.table", "unknown_table",
                     f"there is no table named '{ref.table}' in this dataset", ref.table)
            return None
        if ref.column not in self.schema[ref.table]:
            self.add(f"{where}.column", "unknown_column",
                     f"the table '{ref.table}' has no column named '{ref.column}'", ref.column)
            return None
        if ref.table not in self.reachable:
            if self.plan.source_table in self.schema:  # else the unknown source is the issue
                self.add(f"{where}.table", "table_not_joined",
                         f"the table '{ref.table}' is used but not joined; add a join declared in "
                         "the semantic layer that brings it in", ref.table)
            return None
        return self.schema[ref.table][ref.column]

    # --- terms and metrics ---------------------------------------------------------

    def _measures(self) -> None:
        terms = {t.name: t for t in self.section.terms}
        metrics = {m.name: m for m in self.section.metrics}
        steward_joins = {j.name.casefold(): j for j in self.section.joins}
        for index, measure in enumerate(self.plan.aggregations):
            where = f"aggregations.{index}"
            if isinstance(measure, TermMeasure):
                term = terms.get(measure.name)
                if term is None:
                    self.add(f"{where}.name", "unknown_term",
                             _undeclared("term", measure.name, self.has_section), measure.name)
                    continue
                self.used_terms[measure.name] = term
                # The steward's definition names its join; the plan does not repeat it. The
                # loader matched that name without regard to case, so look it up the same way.
                join = steward_joins[term.join.casefold()]
                left, right = (self._steward_table(join.left), self._steward_table(join.right))
                if left in self.reachable or right in self.reachable:
                    self.reachable.update({left, right})
                    self.used_joins[join.name] = join
                else:
                    self.add(f"{where}.name", "term_not_connected",
                             f"the term '{term.name}' is defined over '{left}' and '{right}', and "
                             "neither is the source table or brought in by a join", measure.name)
            elif isinstance(measure, MetricMeasure):
                metric = metrics.get(measure.name)
                if metric is None:
                    self.add(f"{where}.name", "unknown_metric",
                             _undeclared("metric", measure.name, self.has_section), measure.name)
                    continue
                self.used_metrics[measure.name] = metric
                table = self._steward_table(metric.column)
                if table not in self.reachable:
                    self.add(f"{where}.name", "table_not_joined",
                             f"the metric '{metric.name}' uses the table '{table}', which is not "
                             "joined; add a join declared in the semantic layer that brings it in",
                             measure.name)
            elif measure.column is not None:
                self.column_type(f"{where}.column", measure.column)


def _undeclared(kind: str, name: str, has_section: bool) -> str:
    if not has_section:
        return (f"this dataset has no section in semantic_layer.yaml, so it has no {kind}s; "
                f"'{name}' cannot be used")
    return f"there is no {kind} named '{name}' declared for this dataset in semantic_layer.yaml"


# --- the capability gate (RC-20, US-07) --------------------------------------------------
# Each rule looks at a plan that already names real columns and reports operations the
# pipeline cannot run correctly. A newly found unsupported kind of plan gets a rule here,
# so it stops at validation, before anything is compiled or run.

def _is_numeric(column_type: str) -> bool:
    return column_type.upper().startswith(NUMERIC_PREFIXES)


def _is_date(column_type: str) -> bool:
    return column_type.upper() in DATE_TYPES


def _is_bool(column_type: str) -> bool:
    return column_type.upper() == "BOOLEAN"


def _known_type(check: _Check, ref: ColumnRef) -> str | None:
    """The type of a column that resolved without issues; ``None`` otherwise (already reported)."""
    if ref.table in check.reachable:
        return check.schema.get(ref.table, {}).get(ref.column)
    return None


def _rule_numeric_aggregation(check: _Check) -> None:
    for index, measure in enumerate(check.plan.aggregations):
        if isinstance(measure, AggregateMeasure) and measure.function in ("sum", "avg") and measure.column:
            column_type = _known_type(check, measure.column)
            if column_type and not _is_numeric(column_type):
                check.add(f"aggregations.{index}.function", "unsupported_operation",
                          f"'{measure.function}' needs a number column, and "
                          f"'{measure.column.column}' is {column_type}", measure.column.column)


def _rule_date_operations(check: _Check) -> None:
    bucket = check.plan.time_bucket
    if bucket is not None:
        column_type = _known_type(check, bucket.column)
        if column_type and not _is_date(column_type):
            check.add("time_bucket.column", "unsupported_operation",
                      f"time buckets need a date column, and '{bucket.column.column}' is {column_type}",
                      bucket.column.column)
    for index, flt in enumerate(check.plan.filters):
        if isinstance(flt, RelativeDateFilter):
            column_type = _known_type(check, flt.column)
            if column_type and not _is_date(column_type):
                check.add(f"filters.{index}.column", "unsupported_operation",
                          f"a relative-date filter needs a date column, and "
                          f"'{flt.column.column}' is {column_type}", flt.column.column)


def _value_fits(column_type: str, value: Any) -> bool:
    if _is_bool(column_type):
        return isinstance(value, bool)
    if _is_numeric(column_type):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if _is_date(column_type):
        if not isinstance(value, str):
            return False
        try:
            dt.datetime.fromisoformat(value)
        except ValueError:
            return False
        return True
    return isinstance(value, str)


def _kind_of(column_type: str) -> str:
    if _is_bool(column_type):
        return "true or false"
    if _is_numeric(column_type):
        return "a number"
    if _is_date(column_type):
        return "an ISO date such as 2026-01-31"
    return "text"


def _rule_filter_values(check: _Check) -> None:
    # The message names the column and the expected kind, never the value (H4, TMP-19).
    for index, flt in enumerate(check.plan.filters):
        if isinstance(flt, CompareFilter):
            values = [flt.value]
        elif isinstance(flt, InFilter):
            values = list(flt.values)
        elif isinstance(flt, BetweenFilter):
            values = [flt.low, flt.high]
        else:
            continue
        column_type = _known_type(check, flt.column)
        if column_type and not all(_value_fits(column_type, v) for v in values):
            check.add(f"filters.{index}", "unsupported_operation",
                      f"'{flt.column.column}' is {column_type}, so its filter values must be "
                      f"{_kind_of(column_type)}", flt.column.column)
        if (column_type and isinstance(flt, CompareFilter) and flt.op not in ("=", "!=")
                and _is_bool(column_type)):
            check.add(f"filters.{index}.op", "unsupported_operation",
                      f"'{flt.op}' cannot compare the true/false column '{flt.column.column}'",
                      flt.column.column)


def _rule_grouping(check: _Check) -> None:
    # With aggregations, every plain column in the output or the sort must be a group.
    if not (check.plan.aggregations or check.plan.time_bucket):
        return
    grouped = set(check.plan.group_by)
    for index, ref in enumerate(check.plan.columns):
        if ref not in grouped:
            check.add(f"columns.{index}", "unsupported_operation",
                      f"'{ref.column}' is selected next to an aggregation or time bucket, so it "
                      "must also be in group_by", ref.column)
    for index, sort in enumerate(check.plan.order_by):
        if sort.column is not None and sort.column not in grouped:
            check.add(f"order_by.{index}.column", "unsupported_operation",
                      f"'{sort.column.column}' is sorted on next to an aggregation or time bucket, "
                      "so it must also be in group_by", sort.column.column)


CAPABILITY_RULES: list[Callable[[_Check], None]] = [
    _rule_numeric_aggregation,
    _rule_date_operations,
    _rule_filter_values,
    _rule_grouping,
]
