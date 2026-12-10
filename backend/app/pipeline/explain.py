"""Templated explanations: the headline, summary, "How I read your question" and the plain-English plan.

TMP-13; RC-03, RC-13, DD-04; H1, H5, H9; AR-7; POLICY P-1, P-8, E-1.

Everything here is built by fixed templates from three inputs, and from nothing else:

- the :class:`~app.pipeline.validator.ValidatedPlan` (and the steward's definitions of the
  terms, metrics and joins it uses);
- the :class:`~app.pipeline.compiler.CompiledQuery` made from it (for the absolute dates
  that relative dates were resolved to);
- the executor's :class:`~app.pipeline.executor.QueryResult`.

No model writes any of it (H1, H9): this module imports nothing from ``app.llm``.

**Numbers (RC-03, H5, P-1).** The headline and the summary contain only numbers taken from
the result rows, each written by :func:`format_value`. Numbers from the plan, such as a
top-N limit or a date range, appear only in "How I read your question" and the plan
steps, which describe what was asked, not what was found. A failed run (no result) gives
no headline, no summary and no number. An empty result gives the "no rows matched"
message and no number (P-8).

**Words (RC-13, E-1).** Plain business language: no SQL, no raw plan. System text never
says an answer is "correct" or "guaranteed".
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from app.pipeline.compiler import CompiledQuery
from app.pipeline.executor import QueryResult
from app.pipeline.ir import (
    AggregateMeasure,
    BetweenFilter,
    ColumnRef,
    CompareFilter,
    InFilter,
    MetricMeasure,
    RelativeDateFilter,
    TermMeasure,
)
from app.pipeline.validator import ValidatedPlan, require_validated
from app.semantic.schema import split_ref

NO_ROWS_MESSAGE = "No rows matched your question, so there is no number to show."
FAILED_MESSAGE = "No answer: the query did not finish, so there is no number to show."
TRUNCATED_NOTE = "The result was cut off at the row limit, so not every row is shown."

Status = Literal["answered", "empty", "failed"]

_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December")
_OPS = {"=": "is", "!=": "is not", "<": "is less than", "<=": "is at most",
        ">": "is more than", ">=": "is at least"}
_AGGREGATES = {
    "sum": "the total of {col}",
    "avg": "the average of {col}",
    "min": "the lowest {col}",
    "max": "the highest {col}",
    "count": "the number of rows with a {col} value",
    "count_distinct": "the number of different {col} values",
}


@dataclass(frozen=True)
class PlanExplanation:
    """ "How I read your question" (one line per part of the plan) and the plain-English plan steps."""

    how_i_read: tuple[str, ...]
    plan_steps: tuple[str, ...]


@dataclass(frozen=True)
class InterpretationText:
    """One meaning of an ambiguous question, in words, for the Clarify choices (US-04, RC-20).

    ``measure`` is always set; ``grouping`` and ``time_period`` are ``None`` when the meaning
    has none.
    """

    measure: str
    grouping: str | None
    time_period: str | None


@dataclass(frozen=True)
class Summary:
    """The answer's headline and summary. Both are ``None`` unless the run returned rows."""

    status: Status
    headline: str | None
    summary: str | None
    message: str | None  # the "no rows matched" or failure message, or the cut-off note


_COUNTS = ("count", "count_distinct")


def _nothing_counted(measure: Any, value: Any, metrics: dict) -> bool:
    """No value, or a count of zero: what an ungrouped aggregate gives when no rows matched.

    Only counts qualify: a sum, average, minimum or maximum of 0 is a real value.
    """
    if value is None:
        return True
    if isinstance(measure, TermMeasure):
        counts = True
    elif isinstance(measure, MetricMeasure):
        counts = metrics[measure.name].aggregation in _COUNTS
    else:
        counts = measure.function in _COUNTS
    return counts and value == 0 and not isinstance(value, bool)


def _without_dates(plan: Any) -> Any:
    filters = [f.model_copy(update={"resolved": None}) if isinstance(f, RelativeDateFilter) else f
               for f in plan.filters]
    return plan.model_copy(update={"filters": filters})


# --- formatting ---------------------------------------------------------------------------

def format_value(value: Any) -> str:
    """One result value as text. Every number in a headline or summary is written by this."""
    if value is None:
        return "no value"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, (float, Decimal)):
        return f"{value:,.2f}"
    if isinstance(value, dt.datetime):
        return value.date().isoformat() if value.time() == dt.time() else value.isoformat(sep=" ")
    if isinstance(value, dt.date):
        return value.isoformat()
    return str(value)


def format_date(value: dt.date) -> str:
    """A plan date in words, for "How I read your question": 31 March 2026."""
    return f"{value.day} {_MONTHS[value.month - 1]} {value.year}"


def _literal(value: Any) -> str:
    if isinstance(value, str):
        return f"'{value}'"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _join_words(items: list[str], last: str = "and") -> str:
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} {last} {items[-1]}"


# --- the explainer ------------------------------------------------------------------------

class _Explainer:
    def __init__(self, validated: object, compiled: CompiledQuery):
        self.validated = require_validated(validated)
        if not isinstance(compiled, CompiledQuery):
            raise TypeError("An explanation needs the CompiledQuery made from the validated plan.")
        if compiled.semantic_version != self.validated.semantic_version:
            raise ValueError("The compiled query was not made from this validated plan.")
        self.compiled = compiled
        self.plan = compiled.plan  # the validated plan, with resolved dates filled in
        if _without_dates(self.plan) != _without_dates(self.validated.plan):
            raise ValueError("The compiled query was not made from this validated plan.")
        tables = {self.plan.source_table, *(r.table for r in self._refs())}
        self.qualify = len(tables) > 1 or bool(self.plan.joins)

    def _refs(self) -> list[ColumnRef]:
        refs = list(self.plan.columns) + list(self.plan.group_by) + [f.column for f in self.plan.filters]
        refs += [m.column for m in self.plan.aggregations if isinstance(m, AggregateMeasure) and m.column]
        if self.plan.time_bucket is not None:
            refs.append(self.plan.time_bucket.column)
        return refs

    def col(self, ref: ColumnRef) -> str:
        return f"{ref.column} ({ref.table})" if self.qualify else ref.column

    def steward_col(self, ref: str) -> str:
        table, column = split_ref(ref)
        return f"{column} ({table})" if self.qualify else column

    # --- parts of the plan -------------------------------------------------------

    def measure(self, measure: Any) -> str:
        if isinstance(measure, AggregateMeasure):
            if measure.column is None:
                return f"the number of {self.plan.source_table} rows"
            return _AGGREGATES[measure.function].format(col=self.col(measure.column))
        if isinstance(measure, MetricMeasure):
            metric = self.validated.metrics[measure.name]
            return f"{metric.name} ({metric.description.rstrip('.')})"
        term = self.validated.terms[measure.name]
        return f"the number of '{term.name}' ({term.description.rstrip('.')})"

    def filter(self, flt: Any) -> str:
        col = self.col(flt.column)
        if isinstance(flt, CompareFilter):
            return f"{col} {_OPS[flt.op]} {_literal(flt.value)}"
        if isinstance(flt, InFilter):
            values = _join_words([_literal(v) for v in flt.values], "or")
            return f"{col} is {values}" if len(flt.values) == 1 else f"{col} is one of {values}"
        if isinstance(flt, BetweenFilter):
            return f"{col} is between {_literal(flt.low)} and {_literal(flt.high)}"
        assert isinstance(flt, RelativeDateFilter)
        unit = flt.unit if flt.last == 1 else f"{flt.unit}s"
        text = f"{col} is in the last {flt.last} {unit}"
        if flt.resolved is not None:
            text += f", from {format_date(flt.resolved.start)} to {format_date(flt.resolved.end)}"
        return text

    def term_dates(self) -> list[str]:
        return [f"{r.source.removeprefix('term ')} uses {format_date(r.start)} to {format_date(r.end)}"
                for r in self.compiled.resolved_dates if r.source.startswith("term ")]

    def groups(self) -> list[str]:
        parts = [self.col(ref) for ref in self.plan.group_by]
        bucket = self.plan.time_bucket
        if bucket is not None:
            parts.append(f"{bucket.unit} of {self.col(bucket.column)}")
        return parts

    def sort(self) -> list[str]:
        parts = []
        for sort in self.plan.order_by:
            key = self.col(sort.column) if sort.column is not None else f"'{sort.alias}'"
            parts.append(f"{key}, {'highest' if sort.direction == 'desc' else 'lowest'} first")
        return parts

    # --- the two texts -----------------------------------------------------------

    def explanation(self) -> PlanExplanation:
        plan = self.plan
        read: list[str] = []
        steps: list[str] = [f"Start from the {plan.source_table} table."]

        joins = self._join_names()
        for name in joins:
            join = self.validated.joins[name]
            other = self._other_table(join)
            steps.append(f"Combine it with the {other} table: {join.description.rstrip('.')}.")
            read.append(f"Uses the {other} table through the declared link '{join.name}': "
                        f"{join.description.rstrip('.')}.")

        for measure in plan.aggregations:
            read.append(f"Calculates {self.measure(measure)}, shown as '{measure.alias}'.")
        if plan.columns and not plan.aggregations:
            read.append(f"Lists {_join_words([self.col(r) for r in plan.columns])}.")
        for measure in plan.aggregations:
            if isinstance(measure, TermMeasure):
                term = self.validated.terms[measure.name]
                read.append(f"'{term.name}' means what the business definition says: "
                            f"{term.description.rstrip('.')}.")
        read.extend(f"Term dates: {text}." for text in self.term_dates())

        filters = "; and ".join(self.filter(f) for f in plan.filters)
        if filters:
            read.append(f"Only rows where {filters}.")
            steps.append(f"Keep only the rows where {filters}.")
        groups = self.groups()
        if groups:
            read.append(f"Broken down by {_join_words(groups)}.")
            steps.append(f"Group the rows by {_join_words(groups)}.")
        if plan.aggregations:
            steps.append("Calculate " + _join_words(
                [f"{self.measure(m)} as '{m.alias}'" for m in plan.aggregations]) + ".")
        elif plan.columns:
            steps.append(f"Show {_join_words([self.col(r) for r in plan.columns])}.")
        sorts = self.sort()
        if sorts:
            read.append(f"Sorted by {_join_words(sorts)}.")
            steps.append(f"Sort by {_join_words(sorts)}.")
        if plan.limit is not None:
            what = "the top" if plan.order_by else "the first"
            read.append(f"Shows {what} {plan.limit} {'row' if plan.limit == 1 else 'rows'}.")
            steps.append(f"Keep {what} {plan.limit} {'row' if plan.limit == 1 else 'rows'}.")
        return PlanExplanation(how_i_read=tuple(read), plan_steps=tuple(steps))

    def _join_names(self) -> list[str]:
        names = list(self.plan.joins)
        for name in self.validated.joins:
            if name not in names:
                names.append(name)
        return names

    def _other_table(self, join: Any) -> str:
        left, right = split_ref(join.left)[0], split_ref(join.right)[0]
        return right if left.casefold() == self.plan.source_table.casefold() else left

    # --- the result --------------------------------------------------------------

    def layout(self) -> list[tuple[str, Any]]:
        """The result's columns, in the compiler's output order: bucket, columns, groups, measures."""
        plan = self.plan
        layout: list[tuple[str, Any]] = []
        if plan.time_bucket is not None:
            layout.append(("group", plan.time_bucket.alias))
        layout.extend(("column", ref) for ref in plan.columns)
        layout.extend(("group", ref) for ref in plan.group_by if ref not in plan.columns)
        layout.extend(("measure", m) for m in plan.aggregations)
        return layout

    def summary(self, result: QueryResult | None) -> Summary:
        if result is None:
            return Summary("failed", None, None, FAILED_MESSAGE)
        if not isinstance(result, QueryResult):
            raise TypeError("A summary needs the executor's QueryResult.")
        if result.row_count == 0:
            return Summary("empty", None, None, NO_ROWS_MESSAGE)
        layout = self.layout()
        if len(layout) != len(result.columns):
            raise ValueError("The result does not match the plan it was compiled from.")
        note = TRUNCATED_NOTE if result.truncated else None
        measures = [(i, m) for i, (kind, m) in enumerate(layout) if kind == "measure"]
        labels = [i for i, (kind, _) in enumerate(layout) if kind != "measure"]
        grouped = bool(self.plan.group_by or self.plan.time_bucket)

        if not measures:
            shown = _join_words([self.col(r) for r in self.plan.columns])
            return Summary("answered", f"Matching rows from {self.plan.source_table}",
                           f"The table lists {shown} for the rows that match your question.", note)

        if not grouped:
            row = result.rows[0]
            if all(_nothing_counted(m, row[i], self.validated.metrics) for i, m in measures):
                # Aggregates over no matching rows still give one row of empties (P-8).
                return Summary("empty", None, None, NO_ROWS_MESSAGE)
            parts = [f"{m.alias} is {format_value(row[i])}" for i, m in measures]
            first_index, first = measures[0]
            return Summary("answered", f"{first.alias}: {format_value(row[first_index])}",
                           f"For the {self.plan.source_table} rows that match your question, "
                           f"{_join_words(parts)}.", note)

        index, measure = measures[0]
        ranked = [row for row in result.rows if row[index] is not None]
        if not ranked:
            return Summary("answered", f"{measure.alias}: no value in any group",
                           f"No group has a value for {measure.alias}.", note)
        high = max(ranked, key=lambda r: r[index])
        low = min(ranked, key=lambda r: r[index])
        scope = " among the rows shown" if (result.truncated or self.plan.limit is not None) else ""

        def label(row: tuple) -> str:
            return ", ".join(format_value(row[i]) for i in labels)

        groups = _join_words(self.groups())
        if len(result.rows) == 1:
            return Summary("answered", f"{measure.alias} for {label(high)}: {format_value(high[index])}",
                           f"{measure.alias} by {groups}: {label(high)} has {format_value(high[index])}.", note)
        return Summary(
            "answered",
            f"Highest {measure.alias}: {label(high)} ({format_value(high[index])})",
            f"{measure.alias} by {groups}{scope}: the highest is {label(high)} "
            f"({format_value(high[index])}) and the lowest is {label(low)} ({format_value(low[index])}).",
            note,
        )


# --- the public functions -----------------------------------------------------------------

def explain_plan(validated: object, compiled: CompiledQuery) -> PlanExplanation:
    """ "How I read your question" and the plain-English plan, from the validated plan (H9)."""
    return _Explainer(validated, compiled).explanation()


def describe_interpretation(validated: object, compiled: CompiledQuery) -> InterpretationText:
    """The measure, grouping and time period of one checked meaning, by template (H1, H9).

    ``validated`` is the meaning as a validated plan, and ``compiled`` the query compiled from
    it, for the dates relative periods resolve to. Nothing is run to describe it.
    """
    explainer = _Explainer(validated, compiled)
    plan = explainer.plan
    measure = _join_words([explainer.measure(m) for m in plan.aggregations])
    groups = explainer.groups()
    periods = [explainer.filter(f) for f in plan.filters]
    periods += explainer.term_dates()
    return InterpretationText(
        measure=measure[:1].upper() + measure[1:],
        grouping=_join_words(groups) if groups else None,
        time_period="; and ".join(periods) if periods else None,
    )


def summarize(validated: object, compiled: CompiledQuery, result: QueryResult | None) -> Summary:
    """The headline and summary from the plan and the executed result.

    ``result`` is ``None`` when the run failed: then there is no headline, no summary and no
    number (H5). An empty result gives the "no rows matched" message and no number (P-8).
    """
    return _Explainer(validated, compiled).summary(result)
