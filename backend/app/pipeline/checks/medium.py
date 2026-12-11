"""Medium-risk result checks (TMP-23a, Issue #32; RC-18, US-11, RC-23; H3, H4, H5, H6, H10).

The risk classifier (TMP-22, :mod:`app.pipeline.risk`) decides which checks are mandatory for a
plan: these four are mandatory for a Medium or High plan when they apply. They run after the
answer query, on the validated plan, the compiled query and the result's metadata. Each records
exactly one outcome, as the base checks do (:mod:`app.pipeline.checks.base`):

- **aggregate_type** (plan only): ``failed`` for a ``sum`` or ``avg`` over an identifier column,
  a ``sum`` over a percentage column, or a metric that adds or averages a non-number column.
- **null_handling** (one helper ``SELECT``): ``warning`` when a column a measure reads, a grouping
  column or a filter column has blank values (flow D). Never ``failed``.
- **grouping_grain** (at most one helper ``SELECT``): ``failed`` when the result repeats a group;
  ``warning`` when the grouped result reached the row limit, or every group holds one row.
- **date_boundary** (one helper ``SELECT``): ``warning`` when the period asked about reaches
  beyond the data's dates or lies outside them, when the first or last time bucket is
  incomplete, or when a date-only end date on a TIMESTAMP column cuts off the last day.

``failed`` is a correction signal (H6); ``warning`` is released and recorded for the trust
policy (TMP-24); ``unavailable`` (a helper ``SELECT`` that errors or times out) stops a run
with honest failure when the check is mandatory (owner decision 5A on #32; see
:mod:`app.pipeline.question`).

Every helper ``SELECT`` is built deterministically from the compiled query's own ``FROM`` and
joins (never model-written) and runs through the executor's gate and limits (H3, RC-23); it does
not use up a planning attempt. Messages name columns, checks and limits only: never row values
or counts (H4). The thresholds come from ``medium_checks.yaml`` (owner decision on #32, OD-5),
whose ``version`` is recorded with every outcome.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

import sqlglot
import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError
from sqlglot import exp
from sqlglot.errors import SqlglotError

from app.pipeline.checks.base import (
    BaseChecksConfig,
    CheckOutcome,
    ChecksConfigError,
    _problem,
    is_percentage_column,
    load_config as load_base_config,
    result_layout,
)
from app.pipeline.compiler import CompiledQuery
from app.pipeline.executor import NoActiveDatasetError, QueryError, QueryResult, run_helper_select
from app.pipeline.ir import (
    AggregateMeasure,
    BetweenFilter,
    ColumnRef,
    CompareFilter,
    MetricMeasure,
    RelativeDateFilter,
)
from app.pipeline.sql_gate import DIALECT, UnsafeSQLError
from app.pipeline.validator import ValidatedPlan
from app.semantic.loader import NUMERIC_PREFIXES
from app.semantic.schema import split_ref

CONFIG_PATH = Path(__file__).with_name("medium_checks.yaml")
_HELPER_ERRORS = (QueryError, UnsafeSQLError, NoActiveDatasetError, SqlglotError)
_DATE_TYPES = ("DATE", "TIMESTAMP")


# --- configuration -------------------------------------------------------------------------

class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _AggregateType(_Strict):
    enabled: StrictBool = True
    identifier_names: list[str]
    identifier_suffixes: list[str]


class _NullHandling(_Strict):
    enabled: StrictBool = True
    max_blank_share: float = Field(ge=0.0, lt=1.0)


class _GroupingGrain(_Strict):
    enabled: StrictBool = True
    one_row_groups: StrictBool


class _DateBoundary(_Strict):
    enabled: StrictBool = True
    tolerance_days: int = Field(ge=0)
    partial_buckets: StrictBool
    date_only_end_on_timestamp: StrictBool


class _Checks(_Strict):
    aggregate_type: _AggregateType
    null_handling: _NullHandling
    grouping_grain: _GroupingGrain
    date_boundary: _DateBoundary


class MediumChecksConfig(_Strict):
    """``medium_checks.yaml``: the enabled checks, their thresholds and the config version."""

    version: str = Field(min_length=1)
    checks: _Checks


def load_config(path: Path | None = None) -> MediumChecksConfig:
    """Read and validate the configuration (cached per path).

    Raises :class:`ChecksConfigError`, naming the file and the problem, if it cannot be used.
    """
    target = Path(path or CONFIG_PATH)
    try:
        return _load(str(target))
    except (OSError, yaml.YAMLError, ValidationError, ValueError) as exc:
        raise ChecksConfigError(
            f"The result check configuration {target} cannot be used, so Querious will not start: "
            f"{_problem(exc)}") from None


@lru_cache(maxsize=8)
def _load(path: str) -> MediumChecksConfig:
    with open(path, encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    return MediumChecksConfig.model_validate(raw)


# --- shared helpers ------------------------------------------------------------------------

class _Context:
    """What one check needs: the plan, the query, the result, the column types and the configs."""

    def __init__(self, validated: ValidatedPlan, compiled: CompiledQuery, result: QueryResult,
                 tables: Sequence[Any], config: MediumChecksConfig, base_config: BaseChecksConfig):
        self.validated, self.compiled, self.result = validated, compiled, result
        self.plan = compiled.plan  # relative dates resolved
        self.config, self.base_config = config, base_config
        self.types = {(t.name, c.name): c.type.upper() for t in tables for c in t.columns}

    def outcome(self, check: str, outcome: str, detail: str | None) -> CheckOutcome:
        return CheckOutcome(check, outcome, detail, self.config.version)  # type: ignore[arg-type]

    def is_date(self, table: str, column: str) -> bool:
        return self.types.get((table, column), "").startswith(_DATE_TYPES)

    def is_timestamp(self, table: str, column: str) -> bool:
        return self.types.get((table, column), "").startswith("TIMESTAMP")

    def measured(self) -> list[tuple[str, str, str]]:
        """(table, column, function) for every measure that reads a column (terms excluded)."""
        found = []
        for measure in self.plan.aggregations:
            if isinstance(measure, AggregateMeasure) and measure.column is not None:
                found.append((measure.column.table, measure.column.column, measure.function))
            elif isinstance(measure, MetricMeasure):
                metric = self.validated.metrics[measure.name]
                table, column = split_ref(metric.column)
                found.append((table, column, metric.aggregation))
        return found

    def helper(self, select: list[exp.Expression], *, keep_where: bool) -> list[Any]:
        """One helper SELECT over the compiled query's FROM and joins (its WHERE if asked)."""
        tree = sqlglot.parse_one(self.compiled.sql, dialect=DIALECT).copy()
        tree.set("expressions", select)
        for part in ("group", "order", "limit", "having", "offset") + (() if keep_where else ("where",)):
            tree.set(part, None)
        return list(run_helper_select(tree.sql(dialect=DIALECT)).rows[0])

    def where(self) -> exp.Expression | None:
        tree = sqlglot.parse_one(self.compiled.sql, dialect=DIALECT)
        clause = tree.args.get("where")
        return clause.this.copy() if clause is not None else None


def _column(table: str, column: str) -> exp.Column:
    return exp.Column(this=exp.to_identifier(column, quoted=True), table=exp.to_identifier(table, quoted=True))


def _count_where(condition: exp.Expression | None) -> exp.Expression:
    count = exp.Count(this=exp.Star())
    if condition is None:
        return count
    return exp.Filter(this=count, expression=exp.Where(this=condition))


def _and(*parts: exp.Expression | None) -> exp.Expression | None:
    kept = [p.copy() for p in parts if p is not None]
    if not kept:
        return None
    combined = kept[0]
    for part in kept[1:]:
        combined = exp.And(this=combined, expression=part)
    return combined


def _is_null(table: str, column: str) -> exp.Expression:
    return exp.Is(this=_column(table, column), expression=exp.Null())


def _unique(items):
    seen, kept = set(), []
    for item in items:
        if item not in seen:
            seen.add(item)
            kept.append(item)
    return kept


# --- aggregate_type ------------------------------------------------------------------------

def _is_identifier(column: str, config: MediumChecksConfig) -> bool:
    rule = config.checks.aggregate_type
    name = column.casefold()
    return (name in {n.casefold() for n in rule.identifier_names}
            or any(name.endswith(s.casefold()) for s in rule.identifier_suffixes))


def aggregate_type(ctx: _Context) -> CheckOutcome:
    name = "aggregate_type"
    measures = ctx.measured()
    if not ctx.plan.aggregations:
        return ctx.outcome(name, "passed", "Not applicable: the plan has no aggregation.")
    problems: list[str] = []
    for table, column, function in measures:
        if function in ("sum", "avg") and _is_identifier(column, ctx.config):
            problems.append(f"Adding or averaging the identifier column '{column}' gives a meaningless number.")
        elif function == "sum" and is_percentage_column(column, ctx.base_config):
            problems.append(f"Adding up the percentage column '{column}' gives a meaningless total.")
    for measure in ctx.plan.aggregations:
        if isinstance(measure, MetricMeasure):
            metric = ctx.validated.metrics[measure.name]
            table, column = split_ref(metric.column)
            column_type = ctx.types.get((table, column), "")
            if metric.aggregation in ("sum", "avg") and column_type and not column_type.startswith(NUMERIC_PREFIXES):
                problems.append(f"The metric '{metric.name}' adds or averages '{column}', which is not a number column.")
    if problems:
        return ctx.outcome(name, "failed", " ".join(_unique(problems)))
    return ctx.outcome(name, "passed", None)


# --- null_handling -------------------------------------------------------------------------

def null_handling(ctx: _Context) -> CheckOutcome:
    name = "null_handling"
    plan = ctx.plan
    measured = _unique((t, c) for t, c, _ in ctx.measured())
    grouped = _unique([(r.table, r.column) for r in plan.group_by]
                      + ([(plan.time_bucket.column.table, plan.time_bucket.column.column)]
                         if plan.time_bucket is not None else []))
    filtered = _unique((f.column.table, f.column.column) for f in plan.filters)
    if not (measured or grouped or filtered):
        return ctx.outcome(name, "passed", "Not applicable: no column values are measured, grouped or filtered.")
    where = ctx.where()
    select: list[exp.Expression] = [_count_where(where), _count_where(None)]
    select += [_count_where(_and(where, _is_null(t, c))) for t, c in measured + grouped]
    select += [_count_where(_is_null(t, c)) for t, c in filtered]
    try:
        kept, total, *blanks = ctx.helper(select, keep_where=False)
    except _HELPER_ERRORS as exc:
        return ctx.outcome(name, "unavailable", f"The blank values could not be counted ({type(exc).__name__}).")
    limit = ctx.config.checks.null_handling.max_blank_share

    def over(count: int, of: int) -> bool:
        return bool(count) and of > 0 and count / of > limit

    notes: list[str] = []
    counts = iter(blanks)
    for _, column in measured:
        if over(next(counts), kept):
            notes.append(f"Some values of '{column}' are blank and were left out.")
    for _, column in grouped:
        if over(next(counts), kept):
            notes.append(f"Rows with a blank '{column}' are grouped together as blank.")
    for _, column in filtered:
        if over(next(counts), total):
            notes.append(f"Some rows have a blank '{column}', so the filter can't match them.")
    if notes:
        return ctx.outcome(name, "warning", " ".join(_unique(notes)))
    return ctx.outcome(name, "passed", None)


# --- grouping_grain ------------------------------------------------------------------------

def grouping_grain(ctx: _Context) -> CheckOutcome:
    name = "grouping_grain"
    plan, result = ctx.plan, ctx.result
    if not plan.group_by and plan.time_bucket is None:
        return ctx.outcome(name, "passed", "Not applicable: the plan does not group rows.")
    keys = [i for i, (kind, item) in enumerate(result_layout(ctx.compiled))
            if kind == "group" or (kind == "column" and item in plan.group_by)]
    seen = [tuple(row[i] for i in keys) for row in result.rows]
    if len(set(seen)) < len(seen):
        return ctx.outcome(name, "failed", "The result repeats a group, so its rows do not match the grouping.")
    if result.truncated:
        return ctx.outcome(name, "warning", "The grouped result reached the row limit, so some groups are not shown.")
    if ctx.config.checks.grouping_grain.one_row_groups and plan.limit is None and result.row_count > 1:
        try:
            [considered] = ctx.helper([_count_where(None)], keep_where=True)
        except _HELPER_ERRORS as exc:
            return ctx.outcome(name, "unavailable", f"The rows per group could not be counted ({type(exc).__name__}).")
        if considered == result.row_count:
            columns = [r.column for r in plan.group_by]
            if plan.time_bucket is not None:
                columns.append(plan.time_bucket.column.column)
            names = ", ".join(f"'{c}'" for c in _unique(columns))
            return ctx.outcome(name, "warning",
                               f"Each group holds one row, so grouping by {names} doesn't combine anything.")
    return ctx.outcome(name, "passed", None)


# --- date_boundary -------------------------------------------------------------------------

def _as_date(value: Any) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _date_only(value: Any) -> bool:
    return isinstance(value, str) and len(value.strip()) == 10 and _as_date(value) is not None


def _bucket_start(day: dt.date, unit: str) -> dt.date:
    if unit == "week":
        return day - dt.timedelta(days=day.weekday())
    if unit == "month":
        return day.replace(day=1)
    if unit == "quarter":
        return day.replace(month=(day.month - 1) // 3 * 3 + 1, day=1)
    if unit == "year":
        return day.replace(month=1, day=1)
    return day


def _bucket_end(day: dt.date, unit: str) -> dt.date:
    start = _bucket_start(day, unit)
    if unit == "week":
        return start + dt.timedelta(days=6)
    months = {"month": 1, "quarter": 3, "year": 12}.get(unit)
    if months is None:
        return day
    month = start.month - 1 + months
    following = dt.date(start.year + month // 12, month % 12 + 1, 1)
    return following - dt.timedelta(days=1)


def _periods(ctx: _Context) -> dict[tuple[str, str], list[dt.date | None]]:
    """The period asked about, per date column: [start, end], either end possibly open."""
    periods: dict[tuple[str, str], list[dt.date | None]] = {}

    def narrow(key: tuple[str, str], start: dt.date | None, end: dt.date | None) -> None:
        current = periods.setdefault(key, [None, None])
        if start is not None:
            current[0] = start if current[0] is None else max(current[0], start)
        if end is not None:
            current[1] = end if current[1] is None else min(current[1], end)

    for f in ctx.plan.filters:
        key = (f.column.table, f.column.column)
        if isinstance(f, RelativeDateFilter) and f.resolved is not None:
            narrow(key, f.resolved.start, f.resolved.end)
        elif isinstance(f, BetweenFilter) and ctx.is_date(*key):
            narrow(key, _as_date(f.low), _as_date(f.high))
        elif isinstance(f, CompareFilter) and ctx.is_date(*key):
            day = _as_date(f.value)
            if day is None:
                continue
            if f.op in (">", ">="):
                narrow(key, day, None)
            elif f.op in ("<", "<="):
                narrow(key, None, day)
            elif f.op == "=":
                narrow(key, day, day)
    return periods


def _cut_off_last_day(ctx: _Context) -> list[str]:
    notes = []
    for f in ctx.plan.filters:
        if not ctx.is_timestamp(f.column.table, f.column.column):
            continue
        if (isinstance(f, BetweenFilter) and _date_only(f.high)) or (
                isinstance(f, CompareFilter) and f.op == "<=" and _date_only(f.value)):
            notes.append(f"The end date for '{f.column.column}' has no time, so most of that last day is left out.")
    return notes


def date_boundary(ctx: _Context) -> CheckOutcome:
    name = "date_boundary"
    rule = ctx.config.checks.date_boundary
    periods = _periods(ctx)
    bucket = ctx.plan.time_bucket
    columns = _unique(list(periods) + ([(bucket.column.table, bucket.column.column)] if bucket else []))
    if not columns:
        return ctx.outcome(name, "passed", "Not applicable: the plan uses no date range or period.")
    notes = _cut_off_last_day(ctx) if rule.date_only_end_on_timestamp else []
    select: list[exp.Expression] = []
    for table, column in columns:
        select += [exp.Min(this=_column(table, column)), exp.Max(this=_column(table, column))]
    try:
        values = ctx.helper(select, keep_where=False)
    except _HELPER_ERRORS as exc:
        return ctx.outcome(name, "unavailable", f"The dates in the data could not be read ({type(exc).__name__}).")
    spans = {key: (_as_date(values[2 * i]), _as_date(values[2 * i + 1])) for i, key in enumerate(columns)}
    tolerance = dt.timedelta(days=rule.tolerance_days)

    for key, (start, end) in periods.items():
        first, last = spans[key]
        if first is None or last is None:
            continue  # every value is blank: null_handling reports it
        if (end is not None and end < first) or (start is not None and start > last):
            notes.append(f"The period asked about for '{key[1]}' is outside the dates in the data.")
        elif (start is not None and start < first - tolerance) or (end is not None and end > last + tolerance):
            notes.append(f"The data for '{key[1]}' covers only part of the period asked about.")

    if bucket is not None and bucket.unit != "day" and rule.partial_buckets:
        key = (bucket.column.table, bucket.column.column)
        first, last = spans[key]
        start, end = periods.get(key, [None, None])
        if first is not None and last is not None:
            covered_from = max(first, start) if start is not None else first
            covered_to = min(last, end) if end is not None else last
            if covered_from <= covered_to:
                if covered_from != _bucket_start(covered_from, bucket.unit):
                    notes.append(f"The first {bucket.unit} has only part of its days.")
                if covered_to != _bucket_end(covered_to, bucket.unit):
                    notes.append(f"The last {bucket.unit} has only part of its days.")

    if notes:
        return ctx.outcome(name, "warning", " ".join(_unique(notes)))
    return ctx.outcome(name, "passed", None)


# --- running them ---------------------------------------------------------------------------

MEDIUM_CHECKS: dict[str, Callable[[_Context], CheckOutcome]] = {
    "aggregate_type": aggregate_type,
    "null_handling": null_handling,
    "grouping_grain": grouping_grain,
    "date_boundary": date_boundary,
}


def run_medium_checks(validated: ValidatedPlan, compiled: CompiledQuery, result: QueryResult,
                      tables: Sequence[Any], names: Sequence[str],
                      config: MediumChecksConfig | None = None) -> list[CheckOutcome]:
    """Run the enabled Medium-risk checks among ``names`` (the mandatory ones), in registry order.

    An error inside one check is that check's ``unavailable`` outcome; the others still run.
    """
    config = config or load_config()
    ctx = _Context(validated, compiled, result, tables, config, load_base_config())
    outcomes = []
    for name, check in MEDIUM_CHECKS.items():
        if name not in names or not getattr(config.checks, name).enabled:
            continue
        try:
            outcomes.append(check(ctx))
        except Exception as exc:  # noqa: BLE001 - recorded as this check's outcome, never dropped
            outcomes.append(CheckOutcome(name, "unavailable", f"The check could not run ({type(exc).__name__}).",
                                         config.version))
    return outcomes
