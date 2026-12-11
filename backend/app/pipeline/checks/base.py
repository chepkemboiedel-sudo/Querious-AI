"""Base result sanity checks (TMP-18, Issue #28; RC-03, RISK-02; H3, H4, H5, H6, H10).

They run after the safe executor, on the validated plan, the query compiled from it and the
result. Each records exactly one outcome:

- ``passed``: nothing wrong found (also when the check does not apply, with a detail saying so);
- ``warning``: released, non-blocking. An empty result is a warning, never a retry (POLICY P-8);
- ``failed``: the result is not released and no number is shown (H5). This is the concrete
  signal the correction loop (TMP-19) will use (H6); there is no retry here;
- ``unavailable``: the check could not run (its helper query failed, or the check itself raised
  an error). Recorded, not blocking; the trust policy (TMP-24) will treat it.

**The configuration must be valid to start (owner decision on #28, option C).** The backend
loads ``base_checks.yaml`` at startup (``app.main``); a file that is missing, unreadable or
malformed raises :class:`ChecksConfigError`, naming the file and the problem, and the backend
does not start. Answers are never released without their checks.

The checks and thresholds come from ``base_checks.yaml`` (owner decision on #28, OD-5); its
``version`` is recorded with every outcome. Messages name checks, columns, tables and the
configured limits only, never row values (H4). No model is involved: nothing here judges an
answer (H6).

The three checks:

- **empty_result:** 0 rows, or an ungrouped aggregate whose measures are all NULL or a count of 0.
- **impossible_percentage:** values of a percentage column (by its source column *name*) outside
  the configured range, for ``avg``/``min``/``max`` measures and plainly selected columns.
- **row_multiplication:** after the plan's joins, rows of a table read by a ``sum``/``avg``/
  ``count`` measure must not repeat. One helper ``SELECT``, built from the compiled query's own
  ``FROM``, joins and ``WHERE`` and run through the executor's gate and limits (H3, RC-23),
  compares ``count(*)`` with the number of distinct rows of each such table.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import sqlglot
import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, model_validator
from sqlglot import exp
from sqlglot.errors import SqlglotError

from app.pipeline.compiler import CompiledQuery
from app.pipeline.executor import NoActiveDatasetError, QueryError, QueryResult, run_helper_select
from app.pipeline.ir import AggregateMeasure, ColumnRef, MetricMeasure
from app.pipeline.sql_gate import DIALECT, UnsafeSQLError
from app.pipeline.validator import ValidatedPlan
from app.semantic.schema import split_ref

Outcome = Literal["passed", "failed", "warning", "unavailable"]
OUTCOMES: tuple[Outcome, ...] = ("passed", "failed", "warning", "unavailable")
CONFIG_PATH = Path(__file__).with_name("base_checks.yaml")

_COUNT_LIKE = ("count", "count_distinct")
_DUPLICATE_SENSITIVE = ("sum", "avg", "count")
_PERCENT_CHECKED = ("avg", "min", "max")


# --- configuration -------------------------------------------------------------------------

class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _Toggle(_Strict):
    enabled: StrictBool = True


class _Percentage(_Toggle):
    name_symbols: list[str] = Field(min_length=0)
    name_words: list[str] = Field(min_length=0)
    min: float
    max: float

    @model_validator(mode="after")
    def _range(self) -> "_Percentage":
        if self.min > self.max:
            raise ValueError("min must not be above max")
        return self


class _Multiplication(_Toggle):
    max_ratio: float = Field(ge=1.0)


class _Checks(_Strict):
    empty_result: _Toggle
    impossible_percentage: _Percentage
    row_multiplication: _Multiplication


class BaseChecksConfig(_Strict):
    """``base_checks.yaml``: the enabled checks, their thresholds and the config version."""

    version: str = Field(min_length=1)
    checks: _Checks


class ChecksConfigError(RuntimeError):
    """The check configuration is missing, unreadable or malformed. The backend must not start."""


def _problem(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or '(file)'}: {e['msg']}"
            for e in exc.errors(include_url=False, include_input=False, include_context=False))
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return str(exc).strip() or type(exc).__name__


def load_config(path: Path | None = None) -> BaseChecksConfig:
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
def _load(path: str) -> BaseChecksConfig:
    with open(path, encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    return BaseChecksConfig.model_validate(raw)


# --- results -------------------------------------------------------------------------------

@dataclass(frozen=True)
class CheckOutcome:
    """One check's outcome. ``detail`` holds names and limits only, never row values (H4)."""

    check: str
    outcome: Outcome
    detail: str | None
    config_version: str

    @property
    def blocks_release(self) -> bool:
        return self.outcome == "failed"


Check = Callable[[ValidatedPlan, CompiledQuery, QueryResult, BaseChecksConfig], CheckOutcome]


# --- the result's columns, in the compiler's output order -----------------------------------
# Same order as explain._Explainer.layout(): bucket, columns, groups not in columns, measures.

def _layout(compiled: CompiledQuery) -> list[tuple[str, Any]]:
    plan = compiled.plan
    layout: list[tuple[str, Any]] = []
    if plan.time_bucket is not None:
        layout.append(("group", plan.time_bucket.alias))
    layout.extend(("column", ref) for ref in plan.columns)
    layout.extend(("group", ref) for ref in plan.group_by if ref not in plan.columns)
    layout.extend(("measure", m) for m in plan.aggregations)
    return layout


#: The result's columns, in the compiler's output order (used by the Medium-risk checks too).
result_layout = _layout


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


# --- empty_result ---------------------------------------------------------------------------

def _counts(measure: Any, validated: ValidatedPlan) -> bool:
    if isinstance(measure, AggregateMeasure):
        return measure.function in _COUNT_LIKE
    if isinstance(measure, MetricMeasure):
        return validated.metrics[measure.name].aggregation in _COUNT_LIKE
    return True  # a term counts distinct values


def empty_result(validated: ValidatedPlan, compiled: CompiledQuery, result: QueryResult,
                 config: BaseChecksConfig) -> CheckOutcome:
    name, version = "empty_result", config.version
    if result.row_count == 0:
        return CheckOutcome(name, "warning", "No rows matched the question.", version)
    plan = compiled.plan
    ungrouped = not (plan.columns or plan.group_by or plan.time_bucket)
    if ungrouped and plan.aggregations and result.row_count == 1:
        values = result.rows[0][-len(plan.aggregations):]
        if all(v is None or (_counts(m, validated) and _is_number(v) and v == 0)
               for m, v in zip(plan.aggregations, values)):
            return CheckOutcome(name, "warning",
                                "No rows matched the question: every measure is empty or a count of zero.",
                                version)
    return CheckOutcome(name, "passed", None, version)


# --- impossible_percentage ------------------------------------------------------------------

def is_percentage_column(column: str, config: BaseChecksConfig) -> bool:
    rule = config.checks.impossible_percentage
    if any(symbol in column for symbol in rule.name_symbols):
        return True
    words = {w for w in re.split(r"[^0-9a-z]+", column.casefold()) if w}
    return any(word.casefold() in words for word in rule.name_words)


def impossible_percentage(validated: ValidatedPlan, compiled: CompiledQuery, result: QueryResult,
                          config: BaseChecksConfig) -> CheckOutcome:
    name, version = "impossible_percentage", config.version
    rule = config.checks.impossible_percentage
    checked: list[tuple[int, str]] = []  # (result column index, source column name)
    for index, (kind, item) in enumerate(_layout(compiled)):
        if kind == "column" and isinstance(item, ColumnRef) and is_percentage_column(item.column, config):
            checked.append((index, item.column))
        elif (kind == "measure" and isinstance(item, AggregateMeasure) and item.function in _PERCENT_CHECKED
              and item.column is not None and is_percentage_column(item.column.column, config)):
            checked.append((index, item.column.column))
    if not checked:
        return CheckOutcome(name, "passed", "Not applicable: no percentage column is checked.", version)
    bad = sorted({column for index, column in checked for row in result.rows
                  if _is_number(row[index]) and not rule.min <= float(row[index]) <= rule.max})
    if bad:
        names = ", ".join(f"'{c}'" for c in bad)
        return CheckOutcome(name, "failed",
                            f"The percentage column {names} has a value outside {rule.min:g} to {rule.max:g}.",
                            version)
    return CheckOutcome(name, "passed", None, version)


# --- row_multiplication ---------------------------------------------------------------------

def _affected_tables(validated: ValidatedPlan, compiled: CompiledQuery) -> list[str]:
    """Tables read by a measure that duplicates would inflate (sum, avg, count)."""
    plan = compiled.plan
    tables: list[str] = []
    for measure in plan.aggregations:
        if isinstance(measure, AggregateMeasure) and measure.function in _DUPLICATE_SENSITIVE:
            table = measure.column.table if measure.column is not None else plan.source_table
        elif isinstance(measure, MetricMeasure):
            metric = validated.metrics[measure.name]
            if metric.aggregation not in _DUPLICATE_SENSITIVE:
                continue
            table = split_ref(metric.column)[0]
        else:
            continue  # min, max, count_distinct and terms ignore repeated rows
        if table not in tables:
            tables.append(table)
    return tables


def helper_sql(compiled: CompiledQuery, tables: list[str]) -> str:
    """The compiled query's FROM, joins and WHERE, counting all rows and each table's distinct rows."""
    tree = sqlglot.parse_one(compiled.sql, dialect=DIALECT)
    counts: list[exp.Expression] = [exp.alias_(exp.Count(this=exp.Star()), "joined_rows", quoted=True)]
    for index, table in enumerate(tables):
        rowid = exp.Column(this=exp.to_identifier("rowid"), table=exp.to_identifier(table, quoted=True))
        counts.append(exp.alias_(exp.Count(this=exp.Distinct(expressions=[rowid])), f"rows_{index}", quoted=True))
    helper = tree.copy()
    helper.set("expressions", counts)
    for part in ("group", "order", "limit", "having", "offset"):
        helper.set(part, None)
    return helper.sql(dialect=DIALECT)


def row_multiplication(validated: ValidatedPlan, compiled: CompiledQuery, result: QueryResult,
                       config: BaseChecksConfig) -> CheckOutcome:
    name, version = "row_multiplication", config.version
    if not validated.joins:
        return CheckOutcome(name, "passed", "Not applicable: the plan uses no join.", version)
    tables = _affected_tables(validated, compiled)
    if not tables:
        return CheckOutcome(name, "passed",
                            "Not applicable: no sum, average or count reads a joined table's rows.", version)
    try:
        counted = run_helper_select(helper_sql(compiled, tables))
    except (QueryError, UnsafeSQLError, NoActiveDatasetError, SqlglotError) as exc:
        return CheckOutcome(name, "unavailable",
                            f"The row count after the joins could not be checked ({type(exc).__name__}).",
                            version)
    joined, *distinct = counted.rows[0]
    limit = config.checks.row_multiplication.max_ratio
    repeated = [table for table, rows in zip(tables, distinct) if rows and joined > rows * limit]
    if repeated:
        names = ", ".join(f"'{t}'" for t in repeated)
        return CheckOutcome(name, "failed",
                            f"The joins repeat rows of {names}, so sums, averages or counts over them "
                            "would be inflated.", version)
    return CheckOutcome(name, "passed", None, version)


# --- running them ---------------------------------------------------------------------------

BASE_CHECKS: dict[str, Check] = {
    "empty_result": empty_result,
    "impossible_percentage": impossible_percentage,
    "row_multiplication": row_multiplication,
}


def run_base_checks(validated: ValidatedPlan, compiled: CompiledQuery, result: QueryResult,
                    config: BaseChecksConfig | None = None) -> list[CheckOutcome]:
    """Run every enabled base check, in configuration order. Each returns exactly one outcome.

    An error inside one check is that check's ``unavailable`` outcome; the others still run.
    """
    config = config or load_config()
    outcomes = []
    for name, check in BASE_CHECKS.items():
        if not getattr(config.checks, name).enabled:
            continue
        try:
            outcomes.append(check(validated, compiled, result, config))
        except Exception as exc:  # noqa: BLE001 - recorded as this check's outcome, never dropped
            outcomes.append(CheckOutcome(name, "unavailable",
                                         f"The check could not run ({type(exc).__name__}).", config.version))
    return outcomes
