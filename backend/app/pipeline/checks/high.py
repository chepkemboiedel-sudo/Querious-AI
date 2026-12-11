"""High-risk result checks (TMP-23b, Issue #33; RC-18, RC-23, US-11; H3, H4, H5, H6, H10).

The risk classifier (TMP-22, :mod:`app.pipeline.risk`) makes these mandatory for a High plan
when they apply. They run after the answer query and record exactly one outcome each, as the
base and Medium-risk checks do:

- **join_cardinality** (helper ``SELECT``\\ s, whole tables): ``failed`` when a declared join the
  plan uses repeats key values on both sides (many-to-many), which repeats rows. ``warning`` when
  rows of the "many" side have no match on the other side, or rows have a blank join key: the
  inner join leaves them out.
- **reconciliation** (helper ``SELECT``\\ s): an independent recount of the triggering operation,
  where :func:`reconciliation_applies` (also the risk registry's rule) says it applies. The
  groups of a ``sum`` or ``count`` must add up to the ungrouped total (``failed`` if not;
  ``warning`` when a top-N or truncated answer shows only some groups). A ``sum`` or ``count``
  is recounted from its own table, with a filter on a joined table as a semi-join on the
  declared keys (``failed`` if the join makes it larger, ``warning`` if smaller). An ungrouped,
  unfiltered term is recounted from its definition (``failed`` if it does not match). Other
  measures (avg, min, max, count_distinct) are not recounted.
- **chosen_meaning** (plan only): when the user chose a meaning on the Clarify screen, the
  executed plan must use that meaning's measure, grouping and time period (``failed`` if not).

``failed`` is a correction signal (H6). ``unavailable`` (a helper that errors, a plan shape with no
independent recount, a required recount whose parts are all turned off, or an error while
preparing the checks) stops a run with
honest failure when the check is mandatory (owner decision 5A on #32).

Helper ``SELECT``\\ s are built by code from the compiled query and the declared joins (never
model-written) and run through the executor's gate and limits (H3, RC-23); they do not use up a
planning attempt and do not change the IR. Messages name joins, tables, columns, terms and
measures only: never row values or counts (H4). Thresholds come from ``high_checks.yaml``
(owner decision on #33, OD-5), whose ``version`` is recorded with every outcome.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import sqlglot
import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError
from sqlglot import exp
from sqlglot.errors import SqlglotError

from app.pipeline.checks.base import CheckOutcome, ChecksConfigError, _problem, result_layout
from app.pipeline.compiler import CompiledQuery
from app.pipeline.executor import NoActiveDatasetError, QueryError, QueryResult, run_helper_select
from app.pipeline.ir import AggregateMeasure, MetricMeasure, TermMeasure
from app.pipeline.sql_gate import DIALECT, UnsafeSQLError
from app.pipeline.validator import ValidatedPlan
from app.semantic.schema import split_ref

CONFIG_PATH = Path(__file__).with_name("high_checks.yaml")
_HELPER_ERRORS = (QueryError, UnsafeSQLError, NoActiveDatasetError, SqlglotError)
_ADDITIVE = ("sum", "count")


# --- configuration -------------------------------------------------------------------------

class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _JoinCardinality(_Strict):
    enabled: StrictBool = True
    unique_side: Literal["any", "right"]
    max_unmatched_share: float = Field(ge=0.0, lt=1.0)
    max_blank_key_share: float = Field(ge=0.0, lt=1.0)


class _Reconciliation(_Strict):
    enabled: StrictBool = True
    group_totals: StrictBool
    join_totals: StrictBool
    term_definition: StrictBool
    sum_relative_tolerance: float = Field(ge=0.0, lt=0.01)


class _ChosenMeaning(_Strict):
    enabled: StrictBool = True


class _Checks(_Strict):
    join_cardinality: _JoinCardinality
    reconciliation: _Reconciliation
    chosen_meaning: _ChosenMeaning


class HighChecksConfig(_Strict):
    """``high_checks.yaml``: the enabled checks, their thresholds and the config version."""

    version: str = Field(min_length=1)
    checks: _Checks


def load_config(path: Path | None = None) -> HighChecksConfig:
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
def _load(path: str) -> HighChecksConfig:
    with open(path, encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    return HighChecksConfig.model_validate(raw)


# --- shared helpers ------------------------------------------------------------------------

def _identifier(name: str) -> exp.Identifier:
    return exp.to_identifier(name, quoted=True)


def _table(name: str) -> exp.Table:
    return exp.Table(this=_identifier(name))


def _column(table: str, column: str) -> exp.Column:
    return exp.Column(this=_identifier(column), table=_identifier(table))


def _count(argument: exp.Expression | None = None, *, distinct: bool = False,
           where: exp.Expression | None = None) -> exp.Expression:
    inner: exp.Expression = exp.Star() if argument is None else argument
    if distinct:
        inner = exp.Distinct(expressions=[inner])
    count = exp.Count(this=inner)
    return count if where is None else exp.Filter(this=count, expression=exp.Where(this=where))


def _number(value: Any) -> float | int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    return value if isinstance(value, (int, float)) else None


class _Context:
    def __init__(self, validated: ValidatedPlan, compiled: CompiledQuery, result: QueryResult,
                 tables: Sequence[Any], interpretation: Any, config: HighChecksConfig):
        self.validated, self.compiled, self.result = validated, compiled, result
        self.plan = compiled.plan
        self.interpretation = interpretation
        self.config = config
        # Steward references may differ in case from the dataset's names: resolve them.
        self.tables = {t.name.casefold(): t.name for t in tables}
        self.columns = {(t.name.casefold(), c.name.casefold()): (t.name, c.name) for t in tables for c in t.columns}
        self.tree = sqlglot.parse_one(compiled.sql, dialect=DIALECT)

    def outcome(self, check: str, outcome: str, detail: str | None) -> CheckOutcome:
        return CheckOutcome(check, outcome, detail, self.config.version)  # type: ignore[arg-type]

    def real(self, ref: str) -> tuple[str, str]:
        table, column = split_ref(ref)
        return self.columns.get((table.casefold(), column.casefold()), (table, column))

    def run(self, sql: str) -> list[Any]:
        return list(run_helper_select(sql).rows[0])

    def within(self, value_a: Any, value_b: Any, *, exact: bool) -> bool:
        a, b = _number(value_a), _number(value_b)
        if a is None or b is None:
            return a is None and b is None
        if exact:
            return a == b
        scale = max(abs(a), abs(b))
        return scale == 0 or math.isclose(a, b, rel_tol=self.config.checks.reconciliation.sum_relative_tolerance,
                                          abs_tol=0.0)


# --- join_cardinality ------------------------------------------------------------------------

def _side(ctx: _Context, table: str, column: str) -> tuple[int, int, int]:
    """(rows, rows with a key, distinct keys) of one side, over the whole table."""
    key = _column(table, column)
    sql = exp.select(_count(), _count(key.copy()), _count(key.copy(), distinct=True)).from_(_table(table))
    rows, keyed, distinct = ctx.run(sql.sql(dialect=DIALECT))
    return rows, keyed, distinct


def _unmatched(ctx: _Context, left: tuple[str, str], right: tuple[str, str]) -> tuple[int, int]:
    """Rows with a key but no match on the other side: (left side, right side)."""
    lkey, rkey = _column(*left), _column(*right)
    lnull = exp.Is(this=lkey.copy(), expression=exp.Null())
    rnull = exp.Is(this=rkey.copy(), expression=exp.Null())
    select = exp.select(_count(where=exp.and_(rnull.copy(), exp.not_(lnull.copy()))),
                        _count(where=exp.and_(lnull.copy(), exp.not_(rnull.copy()))))
    select = select.from_(_table(left[0])).join(_table(right[0]), on=exp.EQ(this=lkey, expression=rkey),
                                                join_type="full")
    lost_left, lost_right = ctx.run(select.sql(dialect=DIALECT))
    return lost_left, lost_right


def join_cardinality(ctx: _Context) -> CheckOutcome:
    name = "join_cardinality"
    if not ctx.validated.joins:
        return ctx.outcome(name, "passed", "Not applicable: the plan uses no join.")
    rule = ctx.config.checks.join_cardinality
    failures: list[str] = []
    notes: list[str] = []
    try:
        for join in ctx.validated.joins.values():
            left, right = ctx.real(join.left), ctx.real(join.right)
            lrows, lkeyed, ldistinct = _side(ctx, *left)
            rrows, rkeyed, rdistinct = _side(ctx, *right)
            left_unique, right_unique = lkeyed == ldistinct, rkeyed == rdistinct
            if rule.unique_side == "right" and not right_unique:
                failures.append(f"The join '{join.name}' repeats key values in '{right[0]}', the side that "
                                "must be unique, so it repeats rows.")
                continue
            if not left_unique and not right_unique:
                failures.append(f"The join '{join.name}' repeats key values on both sides, so it repeats rows.")
                continue
            if left[0].casefold() != right[0].casefold():
                lost_left, lost_right = _unmatched(ctx, left, right)
                # The "many" side is the one that is not unique; with a one-to-one join, both.
                many = [(left, lost_left, lrows, right)] if not left_unique else []
                many += [(right, lost_right, rrows, left)] if not right_unique else []
                if left_unique and right_unique:
                    many = [(left, lost_left, lrows, right), (right, lost_right, rrows, left)]
                for side, lost, rows, other in many:
                    if lost and rows and lost / rows > rule.max_unmatched_share:
                        notes.append(f"Some rows of '{side[0]}' have no matching '{other[0]}' and are left out.")
            for side, rows, keyed in ((left, lrows, lkeyed), (right, rrows, rkeyed)):
                blank = rows - keyed
                if blank and rows and blank / rows > rule.max_blank_key_share:
                    notes.append(f"Rows of '{side[0]}' with a blank '{side[1]}' are left out by the join.")
    except _HELPER_ERRORS as exc:
        return ctx.outcome(name, "unavailable", f"The join keys could not be counted ({type(exc).__name__}).")
    if failures:
        return ctx.outcome(name, "failed", " ".join(failures))
    if notes:
        return ctx.outcome(name, "warning", " ".join(dict.fromkeys(notes)))
    return ctx.outcome(name, "passed", None)


# --- reconciliation --------------------------------------------------------------------------

def _measures(ctx: _Context) -> list[tuple[int, Any, exp.Expression]]:
    """(result column index, measure, its compiled expression without the alias)."""
    expressions = ctx.tree.expressions
    found = []
    for index, (kind, item) in enumerate(result_layout(ctx.compiled)):
        if kind == "measure":
            node = expressions[index]
            found.append((index, item, (node.this if isinstance(node, exp.Alias) else node).copy()))
    return found


def _totals(ctx: _Context, expressions: list[exp.Expression]) -> list[Any]:
    """The measures over the compiled query's FROM, joins and WHERE, without grouping."""
    helper = ctx.tree.copy()
    helper.set("expressions", [e.copy() for e in expressions])
    for part in ("group", "order", "limit", "having", "offset"):
        helper.set(part, None)
    return ctx.run(helper.sql(dialect=DIALECT))


def _column_tables(node: exp.Expression) -> set[str]:
    return {c.table.casefold() for c in node.find_all(exp.Column) if c.table}


class _CannotRecount(Exception):
    """The plan's shape has no independent recount (for example, a filter two joins away)."""


def reconciliation_applies(validated: ValidatedPlan) -> bool:
    """When ``reconciliation`` applies: the risk registry uses this too, so they always agree.

    A ``sum`` or ``count`` that groups rows or uses a join, or a term in an ungrouped, unfiltered
    plan (owner decision (b) on #33: only grouped or filtered terms are not required). A term
    that cannot be recounted (for example, over two joins) is then ``unavailable``.
    """
    plan = validated.plan
    additive = any(_kind(validated, m) in _ADDITIVE for m in plan.aggregations)
    grouped = bool(plan.group_by) or plan.time_bucket is not None
    if additive and (grouped or validated.joins):
        return True
    terms = any(isinstance(m, TermMeasure) for m in plan.aggregations)
    return terms and not grouped and not plan.filters


def _kind(validated: ValidatedPlan, measure: Any) -> str | None:
    if isinstance(measure, AggregateMeasure):
        return measure.function
    if isinstance(measure, MetricMeasure):
        return validated.metrics[measure.name].aggregation
    return None


def _conjuncts(node: exp.Expression | None) -> list[exp.Expression]:
    if node is None:
        return []
    if isinstance(node, exp.And):
        return [*_conjuncts(node.this), *_conjuncts(node.expression)]
    if isinstance(node, exp.Paren):
        return _conjuncts(node.this)
    return [node]


def _join_keys(ctx: _Context, table: str, other: str) -> tuple[exp.Column, exp.Column]:
    """The compiled ON keys that join ``table`` directly to ``other``: (key in table, key in other)."""
    for join in ctx.tree.args.get("joins") or []:
        on = join.args.get("on")
        if isinstance(on, exp.EQ) and isinstance(on.this, exp.Column) and isinstance(on.expression, exp.Column):
            sides = {on.this.table.casefold(): on.this, on.expression.table.casefold(): on.expression}
            if set(sides) == {table, other}:
                return sides[table], sides[other]
    raise _CannotRecount


def _group_totals(ctx: _Context, additive, notes, failures) -> None:
    plan, result = ctx.plan, ctx.result
    if result.truncated or plan.limit is not None:
        # Owner decision on #33 (c): shown, but recorded as not checked against the total.
        for _, measure, _ in additive:
            notes.append(f"The groups of '{measure.alias}' could not be checked against its total, because the "
                         "answer shows only some of the groups.")
        return
    totals = _totals(ctx, [e for _, _, e in additive])
    for (index, measure, _), total in zip(additive, totals):
        values = [_number(row[index]) for row in result.rows if row[index] is not None]
        added = sum(v for v in values if v is not None)
        exact = _kind(ctx.validated, measure) == "count"
        if not ctx.within(added, total if total is not None else 0, exact=exact):
            failures.append(f"The groups of '{measure.alias}' do not add up to its total.")


def _independent_total(ctx: _Context, expression: exp.Expression) -> tuple[str, Any]:
    """The measure from its own table only. Filters on that table stay; a filter on a directly
    joined table becomes a semi-join on the declared keys (owner decision on #33 (a))."""
    plan = ctx.plan
    read = _column_tables(expression) or {plan.source_table.casefold()}
    if len(read) != 1:
        raise _CannotRecount
    [table] = read
    where = ctx.tree.args.get("where")
    own: list[exp.Expression] = []
    elsewhere: dict[str, list[exp.Expression]] = {}
    for condition in _conjuncts(where.this if where is not None else None):
        tables = _column_tables(condition)
        if tables <= {table}:
            own.append(condition.copy())
        elif len(tables) == 1:
            elsewhere.setdefault(next(iter(tables)), []).append(condition.copy())
        else:
            raise _CannotRecount
    for other, conditions in elsewhere.items():
        mine, theirs = _join_keys(ctx, table, other)
        keys = exp.select(theirs.copy()).from_(_table(ctx.tables.get(other, other))).where(exp.and_(*conditions))
        own.append(exp.In(this=mine.copy(), query=keys.subquery()))
    alone = exp.select(expression.copy()).from_(_table(ctx.tables.get(table, table)))
    if own:
        alone = alone.where(exp.and_(*own))
    [value] = ctx.run(alone.sql(dialect=DIALECT))
    return ctx.tables.get(table, table), value


def _join_totals(ctx: _Context, additive, notes, failures) -> None:
    # Only the sum and count measures are recounted (owner decision on #33 (d)).
    joined = _totals(ctx, [e for _, _, e in additive])
    for (_, measure, expression), with_join in zip(additive, joined):
        real, without = _independent_total(ctx, expression)
        exact = _kind(ctx.validated, measure) == "count"
        if ctx.within(with_join, without, exact=exact):
            continue
        a, b = _number(with_join) or 0, _number(without) or 0
        if a > b:
            failures.append(f"The join makes the total of '{measure.alias}' larger than the same total from "
                            f"'{real}' alone.")
        else:
            notes.append(f"Some rows of '{real}' have no match in the join, so the total of '{measure.alias}' "
                         "leaves them out.")


def _term_definition(ctx: _Context, terms, failures) -> None:
    joins = ctx.tree.args.get("joins") or []
    if len(joins) != 1:
        raise _CannotRecount
    on = joins[0].args.get("on")
    for index, measure, expression in terms:
        counted = expression.this.find(exp.Column) if isinstance(expression, exp.Filter) else None
        if counted is None or not isinstance(on, exp.EQ):
            raise _CannotRecount
        count_table = counted.table.casefold()
        keys = {c.table.casefold(): c for c in (on.this, on.expression) if isinstance(c, exp.Column)}
        others = [t for t in keys if t != count_table]
        if count_table not in keys or len(others) != 1:
            raise _CannotRecount
        other = others[0]
        condition = expression.expression.this.copy()
        in_condition = _column_tables(condition)
        subquery = exp.select(keys[other].copy()).from_(_table(ctx.tables.get(other, other)))
        if in_condition <= {other}:
            outer: exp.Expression = exp.In(this=keys[count_table].copy(), query=subquery.where(condition).subquery())
        elif in_condition <= {count_table}:
            outer = exp.and_(condition, exp.In(this=keys[count_table].copy(), query=subquery.subquery()))
        else:
            raise _CannotRecount
        independent = exp.select(_count(counted.copy(), distinct=True)).from_(
            _table(ctx.tables.get(count_table, count_table))).where(outer)
        [recounted] = ctx.run(independent.sql(dialect=DIALECT))
        if not ctx.result.rows or not ctx.within(ctx.result.rows[0][index], recounted, exact=True):
            failures.append(f"The term '{measure.name}' does not match its definition when counted independently.")


def reconciliation(ctx: _Context) -> CheckOutcome:
    name = "reconciliation"
    if not reconciliation_applies(ctx.validated):
        return ctx.outcome(name, "passed", "Not applicable: no sum or count with groups or a join, and no "
                                           "ungrouped, unfiltered term, to recount.")
    rule = ctx.config.checks.reconciliation
    measures = _measures(ctx)
    additive = [m for m in measures if _kind(ctx.validated, m[1]) in _ADDITIVE]
    terms = [m for m in measures if isinstance(m[1], TermMeasure)]
    grouped = bool(ctx.plan.group_by) or ctx.plan.time_bucket is not None
    parts = []
    if additive and grouped:
        parts.append(("group_totals", lambda n, f: _group_totals(ctx, additive, n, f)))
    if additive and ctx.validated.joins:
        parts.append(("join_totals", lambda n, f: _join_totals(ctx, additive, n, f)))
    if terms and not grouped and not ctx.plan.filters:
        parts.append(("term_definition", lambda n, f: _term_definition(ctx, terms, f)))
    enabled = [(part, run) for part, run in parts if getattr(rule, part)]
    if not enabled:
        # A required recount that is turned off is not a pass (as on #32, review F1).
        return ctx.outcome(name, "unavailable", "The check is turned off in the configuration.")
    notes: list[str] = []
    failures: list[str] = []
    try:
        for _, run in enabled:
            run(notes, failures)
    except _HELPER_ERRORS as exc:
        return ctx.outcome(name, "unavailable", f"The independent totals could not be computed ({type(exc).__name__}).")
    except _CannotRecount:
        return ctx.outcome(name, "unavailable", "The totals of this plan cannot be recounted independently.")
    if failures:
        return ctx.outcome(name, "failed", " ".join(failures))
    if notes:
        return ctx.outcome(name, "warning", " ".join(notes))
    return ctx.outcome(name, "passed", None)


# --- chosen_meaning ------------------------------------------------------------------------

def _without(dumped: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in dumped.items() if k not in keys}


def chosen_meaning(ctx: _Context) -> CheckOutcome:
    name = "chosen_meaning"
    if ctx.interpretation is None:
        return ctx.outcome(name, "passed", "Not applicable: no meaning was chosen.")
    # ``interpretation`` is the chosen meaning as recorded in the audit log (the Interpretation
    # model's JSON form): the measure, grouping and time period are compared as plain data.
    chosen = dict(ctx.interpretation)
    plan = ctx.validated.plan
    problems: list[str] = []
    wanted = _without(dict(chosen.get("measure") or {}), "alias")
    if not any(_without(m.model_dump(mode="json"), "alias") == wanted for m in plan.aggregations):
        problems.append("its measure")
    grouped = {(r.table.casefold(), r.column.casefold()) for r in plan.group_by}
    if grouped != {(str(r["table"]).casefold(), str(r["column"]).casefold()) for r in chosen.get("group_by") or []}:
        problems.append("its grouping")
    period = chosen.get("time_period")
    if period is not None:
        period = _without(dict(period), "resolved")
        if not any(_without(f.model_dump(mode="json"), "resolved") == period for f in plan.filters):
            problems.append("its time period")
    if problems:
        return ctx.outcome(name, "failed", "The plan does not use the meaning you chose: "
                           + ", ".join(problems) + " differ" + ("s" if len(problems) == 1 else "") + ".")
    return ctx.outcome(name, "passed", None)


# --- running them ---------------------------------------------------------------------------

HIGH_CHECKS: dict[str, Callable[[_Context], CheckOutcome]] = {
    "join_cardinality": join_cardinality,
    "reconciliation": reconciliation,
    "chosen_meaning": chosen_meaning,
}


def run_high_checks(validated: ValidatedPlan, compiled: CompiledQuery, result: QueryResult,
                    tables: Sequence[Any], names: Sequence[str], interpretation: Any = None,
                    config: HighChecksConfig | None = None) -> list[CheckOutcome]:
    """Run the enabled High-risk checks among ``names`` (the mandatory ones), in registry order.

    ``interpretation`` is the meaning the user chose on the Clarify screen, if any. An error
    inside one check is that check's ``unavailable`` outcome; the others still run.
    """
    config = config or load_config()
    wanted = [name for name in HIGH_CHECKS if name in names and getattr(config.checks, name).enabled]
    try:
        ctx = _Context(validated, compiled, result, tables, interpretation, config)
    except Exception as exc:  # noqa: BLE001 - every requested check is recorded, never dropped
        return [CheckOutcome(name, "unavailable", f"The check could not run ({type(exc).__name__}).", config.version)
                for name in wanted]
    outcomes = []
    for name, check in HIGH_CHECKS.items():
        if name not in wanted:
            continue
        try:
            outcomes.append(check(ctx))
        except Exception as exc:  # noqa: BLE001 - recorded as this check's outcome, never dropped
            outcomes.append(CheckOutcome(name, "unavailable", f"The check could not run ({type(exc).__name__}).",
                                         config.version))
    return outcomes
