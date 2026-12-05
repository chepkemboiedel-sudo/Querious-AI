"""SQL compiler: a validated plan -> exactly one read-only ``SELECT`` (TMP-11; RC-01, RC-02, RC-05, RC-06; H2, H3, H8).

Sits between the validator and the safe executor (SDD Figure 1). It is deterministic code:
no model is called and no SQL text from a model is accepted (H2, AR-1). It executes nothing;
running the SQL is the executor's job (TMP-12).

- **Input.** Only a :class:`~app.pipeline.validator.ValidatedPlan` (checked with
  ``require_validated``), plus the active dataset's semantic-layer section and the date
  that relative dates are counted back from.
- **Identifiers.** Every table, column and alias is built as a SQLGlot identifier and
  always quoted, never put together with string concatenation (owner decision on #8,
  option b). So ``Amount (USD)`` is one column, and a name such as ``a"; DROP TABLE x --``
  is one quoted identifier, never SQL.
- **Values.** Filter values are emitted as SQLGlot literals, so ``'; DROP TABLE x; --``
  stays a string.
- **Joins (defence in depth, RC-05).** Every join the SQL uses must be declared, with the
  same definition, in the active section passed in here, even if a plan reached the
  compiler without the validator. Otherwise :class:`CompileError` is raised.
- **Terms.** A semantic-layer term compiles to its declared join plus its filter, with a
  distinct count: ``COUNT(DISTINCT col) FILTER (WHERE ...)``. No subquery. The filter is
  on the aggregate, not in ``WHERE``. The term's join, though, applies to the whole query,
  so when the plan did not ask for that join itself, a term may only sit next to other
  terms: next to an aggregate or a metric the join would repeat or drop rows and change
  that number, so the plan is refused with :class:`CompileError` (fails honestly, OQ-02).
- **Relative dates.** Resolved to absolute dates before compiling, from ``today``. "The
  last N units" is the inclusive range from ``today`` minus N units (clamped to the month's
  last day for months, quarters and years) to ``today``. The dates used are returned in
  :attr:`CompiledQuery.resolved_dates` and in the plan copy :attr:`CompiledQuery.plan`
  (its ``resolved`` fields), so they can be recorded.
- **Determinism (RC-06, AR-10).** The output depends only on the plan, the section and
  ``today``: the same inputs give byte-identical SQL, in any process.
- **Parse-back check (H3).** The generated SQL is parsed again with SQLGlot and refused if
  it is not one read-only ``SELECT`` (:func:`check_read_only_select`).

Output columns, in order: the time bucket, the selected columns, any ``group_by`` column
not already selected (so a grouped answer carries its group labels), then the measures.
"""

from __future__ import annotations

import calendar
import datetime as dt
import math
from dataclasses import dataclass
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from app.pipeline.ir import (
    AggregateMeasure,
    BetweenFilter,
    ColumnRef,
    CompareFilter,
    DateRange,
    InFilter,
    MetricMeasure,
    QueryPlan,
    RelativeDateFilter,
    TermMeasure,
)
from app.pipeline.validator import ValidatedPlan, require_validated
from app.semantic.loader import ActiveSemanticLayer
from app.semantic.schema import Filter as StewardFilter
from app.semantic.schema import Join, split_ref

DIALECT = "duckdb"


class CompileError(ValueError):
    """The plan cannot be compiled, or the result is not one read-only ``SELECT``."""


class UnsafeSQLError(CompileError):
    """SQL text is not exactly one read-only ``SELECT`` (H3)."""


@dataclass(frozen=True)
class ResolvedDate:
    """One relative date and the absolute, inclusive range it was resolved to."""

    source: str  # "filters.<i>" or "term '<name>'"
    last: int
    unit: str
    start: dt.date
    end: dt.date


@dataclass(frozen=True)
class CompiledQuery:
    """The compiled ``SELECT`` and what it was compiled from."""

    sql: str
    plan: QueryPlan  # the validated plan with every relative-date filter's ``resolved`` filled
    today: dt.date
    resolved_dates: tuple[ResolvedDate, ...]
    semantic_version: str


# --- the entry point ---------------------------------------------------------------------

def compile_plan(validated: object, semantic: ActiveSemanticLayer, *, today: dt.date) -> CompiledQuery:
    """Compile a :class:`ValidatedPlan` to one read-only ``SELECT``.

    ``semantic`` is the active dataset's section, checked again here (RC-05). ``today`` is the
    date relative dates count back from; pass it in, so the result is reproducible.
    """
    validated = require_validated(validated)
    if not isinstance(today, dt.date) or isinstance(today, dt.datetime):
        raise CompileError("'today' must be a date.")
    if validated.semantic_version != semantic.version:
        raise CompileError(
            "The plan was validated against a different version of the semantic layer than the "
            "active one. Validate it again."
        )
    builder = _Builder(validated, semantic, today)
    sql = builder.build().sql(dialect=DIALECT)
    check_read_only_select(sql)
    return CompiledQuery(
        sql=sql,
        plan=builder.resolved_plan(),
        today=today,
        resolved_dates=tuple(builder.resolved),
        semantic_version=semantic.version,
    )


# --- the parse-back check (H3) -----------------------------------------------------------

_WRITE_OR_DDL: tuple[type[exp.Expression], ...] = (
    exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter,
    exp.Into, exp.Copy, exp.Command, exp.Pragma, exp.Set, exp.Use, exp.Transaction,
    exp.Commit, exp.Rollback, exp.TruncateTable, exp.Attach, exp.Detach, exp.LoadData,
)


def check_read_only_select(sql: str) -> None:
    """Raise :class:`UnsafeSQLError` unless ``sql`` is exactly one read-only ``SELECT``.

    Refused: empty input, text SQLGlot cannot parse, more than one statement, any statement
    that is not a ``SELECT`` (DML, DDL, ``COPY``, ``PRAGMA``, ``SET`` ...), and a ``SELECT``
    that contains a write, DDL or ``SELECT ... INTO``.
    """
    try:
        statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
    except SqlglotError:
        raise UnsafeSQLError("The SQL could not be parsed, so it is not run.") from None
    if len(statements) != 1:
        raise UnsafeSQLError(
            f"Exactly one statement may run; found {len(statements)}."
        )
    statement = statements[0]
    if not isinstance(statement, exp.Select):
        raise UnsafeSQLError(
            f"Only a read-only SELECT may run; this is a {statement.key.upper()} statement."
        )
    for node in statement.walk():
        if isinstance(node, _WRITE_OR_DDL):
            raise UnsafeSQLError(
                f"Only a read-only SELECT may run; it contains {node.key.upper()}."
            )


# --- building the SELECT -----------------------------------------------------------------

_AGGREGATES = {"sum": exp.Sum, "avg": exp.Avg, "min": exp.Min, "max": exp.Max}
_COMPARE = {
    "=": exp.EQ, "!=": exp.NEQ, "<": exp.LT, "<=": exp.LTE, ">": exp.GT, ">=": exp.GTE,
}


def _identifier(name: str) -> exp.Identifier:
    return exp.to_identifier(name, quoted=True)


def _table(name: str) -> exp.Table:
    return exp.Table(this=_identifier(name))


def _column(table: str, column: str) -> exp.Column:
    return exp.Column(this=_identifier(column), table=_identifier(table))


def _ref(ref: ColumnRef) -> exp.Column:
    return _column(ref.table, ref.column)


def _steward_column(ref: str) -> exp.Column:
    return _column(*split_ref(ref))


def _literal(value: Any) -> exp.Expression:
    if isinstance(value, bool):
        return exp.true() if value else exp.false()
    if isinstance(value, int):
        return exp.Literal.number(str(value))
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CompileError("A filter value must be a finite number.")
        return exp.Literal.number(repr(value))
    if isinstance(value, str):
        return exp.Literal.string(value)
    raise CompileError(f"A filter value of type {type(value).__name__} cannot be compiled.")


def _date(value: dt.date) -> exp.Expression:
    return exp.cast(exp.Literal.string(value.isoformat()), "DATE")


def _date_range(column: exp.Expression, start: dt.date, end: dt.date) -> exp.Expression:
    # ``>= start AND < end + 1 day`` keeps the whole last day for DATE and TIMESTAMP columns.
    return exp.and_(
        exp.GTE(this=column, expression=_date(start)),
        exp.LT(this=column.copy(), expression=_date(end + dt.timedelta(days=1))),
        copy=False,
    )


def resolve_last(today: dt.date, last: int, unit: str) -> tuple[dt.date, dt.date]:
    """"The last ``last`` ``unit``s" up to ``today``, as an inclusive (start, end) range."""
    if unit == "day":
        return today - dt.timedelta(days=last), today
    if unit == "week":
        return today - dt.timedelta(weeks=last), today
    months = {"month": 1, "quarter": 3, "year": 12}[unit] * last
    index = today.year * 12 + (today.month - 1) - months
    year, month = divmod(index, 12)
    month += 1
    day = min(today.day, calendar.monthrange(year, month)[1])
    return dt.date(year, month, day), today


class _Builder:
    def __init__(self, validated: ValidatedPlan, semantic: ActiveSemanticLayer, today: dt.date):
        self.validated = validated
        self.plan = validated.plan
        self.section = semantic.section
        self.today = today
        self.resolved: list[ResolvedDate] = []
        self._filters: list[Any] = list(self.plan.filters)

    # --- the active section is the authority (RC-05) ------------------------------

    def _declared_join(self, name: str) -> Join:
        declared = {j.name: j for j in self.section.joins}
        join = declared.get(name)
        if join is None or self.validated.joins.get(name, join) != join:
            raise CompileError(
                f"The join '{name}' is not declared in the active dataset's semantic layer, "
                "so it cannot be compiled."
            )
        return join

    def _declared(self, kind: str, name: str, items: list, used: dict) -> Any:
        found = next((item for item in items if item.name == name), None)
        if found is None or used.get(name) != found:
            raise CompileError(
                f"The {kind} '{name}' is not declared in the active dataset's semantic layer, "
                "so it cannot be compiled."
            )
        return found

    # --- FROM and JOIN ------------------------------------------------------------

    def _joins(self) -> list[Join]:
        names: list[str] = list(self.plan.joins)
        for measure in self.plan.aggregations:
            if isinstance(measure, TermMeasure):
                term = self._declared("term", measure.name, self.section.terms, self.validated.terms)
                join = next((j for j in self.section.joins if j.name.casefold() == term.join.casefold()), None)
                if join is None:
                    raise CompileError(
                        f"The term '{term.name}' uses the join '{term.join}', which is not declared "
                        "in the active dataset's semantic layer."
                    )
                if join.name not in names:
                    self._refuse_measures_changed_by(term.name, join.name)
                    names.append(join.name)
        for name in names:
            if name not in self.validated.joins:
                raise CompileError(
                    f"The join '{name}' was not part of the validated plan, so it cannot be compiled."
                )
        return [self._declared_join(name) for name in names]

    def _refuse_measures_changed_by(self, term: str, join: str) -> None:
        # A term brings its join into the whole query. Next to an aggregate or a metric that
        # join would repeat rows (fan-out) and drop unmatched ones, so that number would be
        # wrong with no error. Fail honestly instead (OQ-02, H5).
        if any(not isinstance(m, TermMeasure) for m in self.plan.aggregations):
            raise CompileError(
                f"The term '{term}' needs the join '{join}', which would change the other "
                "measures in this plan. Ask for the term on its own, or add the join to the plan."
            )

    def _from_and_joins(self, select: exp.Select) -> exp.Select:
        select = select.from_(_table(self.plan.source_table), copy=False)
        present = {self.plan.source_table.casefold()}
        for join in self._joins():
            left, right = split_ref(join.left)[0], split_ref(join.right)[0]
            if left.casefold() in present and right.casefold() in present:
                raise CompileError(f"The join '{join.name}' joins two tables that are already in use.")
            if left.casefold() in present:
                new = right
            elif right.casefold() in present:
                new = left
            else:
                raise CompileError(
                    f"The join '{join.name}' does not connect to the tables already in use."
                )
            on = exp.EQ(this=_steward_column(join.left), expression=_steward_column(join.right))
            select = select.join(_table(new), on=on, join_type="inner", copy=False)
            present.add(new.casefold())
        return select

    # --- SELECT list --------------------------------------------------------------

    def _bucket(self) -> exp.Expression | None:
        bucket = self.plan.time_bucket
        if bucket is None:
            return None
        return exp.DateTrunc(this=_ref(bucket.column), unit=exp.Literal.string(bucket.unit))

    def _measure(self, measure: Any, index: int) -> exp.Expression:
        if isinstance(measure, AggregateMeasure):
            return self._aggregate(measure.function, _ref(measure.column) if measure.column else None)
        if isinstance(measure, MetricMeasure):
            metric = self._declared("metric", measure.name, self.section.metrics, self.validated.metrics)
            return self._aggregate(metric.aggregation, _steward_column(metric.column))
        if isinstance(measure, TermMeasure):
            term = self._declared("term", measure.name, self.section.terms, self.validated.terms)
            count = exp.Count(this=exp.Distinct(expressions=[_steward_column(term.count_distinct)]))
            condition = self._steward_filter(term.filter, f"term '{term.name}'")
            return exp.Filter(this=count, expression=exp.Where(this=condition))
        raise CompileError(f"aggregations.{index}: this kind of measure cannot be compiled.")

    @staticmethod
    def _aggregate(function: str, column: exp.Expression | None) -> exp.Expression:
        if function == "count":
            return exp.Count(this=column if column is not None else exp.Star())
        if function == "count_distinct":
            return exp.Count(this=exp.Distinct(expressions=[column]))
        return _AGGREGATES[function](this=column)

    # --- filters ------------------------------------------------------------------

    def _relative(self, source: str, column: exp.Expression, last: int, unit: str) -> tuple[exp.Expression, ResolvedDate]:
        start, end = resolve_last(self.today, last, unit)
        record = ResolvedDate(source=source, last=last, unit=unit, start=start, end=end)
        self.resolved.append(record)
        return _date_range(column, start, end), record

    def _filter(self, index: int, flt: Any) -> exp.Expression:
        column = _ref(flt.column)
        if isinstance(flt, CompareFilter):
            return _COMPARE[flt.op](this=column, expression=_literal(flt.value))
        if isinstance(flt, InFilter):
            return exp.In(this=column, expressions=[_literal(v) for v in flt.values])
        if isinstance(flt, BetweenFilter):
            return exp.Between(this=column, low=_literal(flt.low), high=_literal(flt.high))
        if isinstance(flt, RelativeDateFilter):
            # Always resolved from ``today`` here; a ``resolved`` value in the draft is replaced.
            condition, record = self._relative(f"filters.{index}", column, flt.last, flt.unit)
            self._filters[index] = flt.model_copy(
                update={"resolved": DateRange(start=record.start, end=record.end)}
            )
            return condition
        raise CompileError(f"filters.{index}: this kind of filter cannot be compiled.")

    def _steward_filter(self, condition: StewardFilter, source: str) -> exp.Expression:
        column = _steward_column(condition.column)
        if condition.op == "within_last_days":
            return self._relative(source, column, int(condition.value), "day")[0]
        if condition.op == "in":
            return exp.In(this=column, expressions=[_literal(v) for v in condition.value])
        return _COMPARE[condition.op](this=column, expression=_literal(condition.value))

    # --- the whole statement ------------------------------------------------------

    def build(self) -> exp.Select:
        plan = self.plan
        outputs: list[exp.Expression] = []
        bucket = self._bucket()
        if bucket is not None:
            outputs.append(exp.alias_(bucket, _identifier(plan.time_bucket.alias), copy=False))
        outputs.extend(_ref(ref) for ref in plan.columns)
        outputs.extend(_ref(ref) for ref in plan.group_by if ref not in plan.columns)
        for index, measure in enumerate(plan.aggregations):
            outputs.append(exp.alias_(self._measure(measure, index), _identifier(measure.alias), copy=False))

        select = exp.Select(expressions=outputs)
        select = self._from_and_joins(select)

        conditions = [self._filter(i, f) for i, f in enumerate(plan.filters)]
        if conditions:
            select = select.where(exp.and_(*conditions, copy=False), copy=False)

        groups: list[exp.Expression] = [_ref(ref) for ref in plan.group_by]
        if bucket is not None:
            groups.append(bucket.copy())
        if groups:
            select = select.group_by(*groups, copy=False)

        order: list[exp.Expression] = []
        for sort in plan.order_by:
            key = _ref(sort.column) if sort.column is not None else exp.Column(this=_identifier(sort.alias))
            order.append(exp.Ordered(this=key, desc=sort.direction == "desc"))
        if order:
            select = select.order_by(*order, copy=False)

        if plan.limit is not None:
            select = select.limit(exp.Literal.number(str(plan.limit)), copy=False)
        return select

    def resolved_plan(self) -> QueryPlan:
        return self.plan.model_copy(update={"filters": self._filters})
