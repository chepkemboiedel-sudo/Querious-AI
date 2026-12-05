"""The query plan (IR) 🔒 (ARCHITECTURE.md Section 5; RC-02, DD-02, OQ-02, H2).

The planner asks the LLM for one JSON object of this shape. The validator, compiler, risk
classifier and trust policy all read the same model. It is a plan, not SQL: SQL is compiled
from a validated plan by deterministic code, never taken from the model (H2, AR-1).

What a plan can say is fixed to the SDD 2.3 / OQ-02 list, and nothing else:

- ``columns``: column selection (implied by OQ-02 and RC-18);
- ``filters``: compare, ``in``, ``between`` and relative-date filters;
- ``aggregations``: an aggregate function over one column, or a reference to a
  semantic-layer metric or term;
- ``group_by``: grouping columns;
- ``time_bucket``: one date column cut into day/week/month/quarter/year buckets;
- ``order_by``: sorting;
- ``limit``: top-N;
- ``joins``: names of joins declared in ``semantic_layer.yaml``.

There are no window functions, nested subqueries or free SQL (OD-2). Unknown fields are
rejected, so an unsupported operation fails honestly instead of being dropped. No field
carries SQL or an expression. Names (tables, columns, aliases, joins, terms, metrics) are
plain data: the validator accepts only names that exactly match a real column or a declared
term, metric or join (TMP-10; H8, AR-6), and the compiler always quotes them as identifiers
(TMP-11; H2, AR-1). So a name may contain any printable character a CSV header can have,
such as ``Amount (USD)`` or ``Customer's ID`` (owner decision on #8, option b); only blank
names, names over 128 characters and control characters are refused. Filter values are
typed literals that the compiler always emits as literals, never objects or expressions.

This module checks only the shape. Whether the names exist in the active dataset and the
semantic layer is the validator's job (TMP-10). Relative dates stay relative here; the
absolute dates they resolve to are recorded in ``resolved`` before compiling
(ARCHITECTURE.md Section 8, "Dates").

Use :func:`parse_plan` / :func:`parse_plan_json` to read a plan: they raise
:class:`PlanSchemaError`, whose ``issues`` name each field and its problem. The
messages are built without the input values (``include_input=False``), so they carry no row
values and can be fed back to the planner (H4 / TMP-19); a few pydantic messages may still
echo text the model itself wrote, such as an unknown ``kind`` tag.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Annotated, Any, Literal, Union

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    StringConstraints,
    ValidationError,
    model_validator,
)

IR_VERSION = 1

# --- names: plain data ------------------------------------------------------------------
# Column names come from CSV headers, so any printable character must stay allowed (owner
# decision on #8, option b). Safety comes from exact matching (TMP-10) and identifier
# quoting (TMP-11), not from the character set. Control characters (C0, DEL, C1) and the
# Unicode line and paragraph separators are refused.
_NAME_PROBLEM = "a name cannot contain control characters or line breaks"


def _not_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("a name cannot be blank")
    return value


Name = Annotated[
    str,
    StringConstraints(min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f-\x9f\u2028\u2029]+$"),
    AfterValidator(_not_blank),
]

# A literal value in a filter. Strict, so "5" stays a string and true stays a boolean.
Scalar = Union[StrictBool, StrictInt, StrictFloat, StrictStr]

AggregateFunction = Literal["sum", "avg", "min", "max", "count", "count_distinct"]
CompareOp = Literal["=", "!=", "<", "<=", ">", ">="]
TimeUnit = Literal["day", "week", "month", "quarter", "year"]
SortDirection = Literal["asc", "desc"]

MAX_TOP_N = 5000  # never more than the executor's row limit (H3)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ColumnRef(_Strict):
    """One column of one table, as names only."""

    table: Name
    column: Name


# --- filters -----------------------------------------------------------------------------

class CompareFilter(_Strict):
    kind: Literal["compare"]
    column: ColumnRef
    op: CompareOp
    value: Scalar


class InFilter(_Strict):
    kind: Literal["in"]
    column: ColumnRef
    values: list[Scalar] = Field(min_length=1)


class BetweenFilter(_Strict):
    """``low <= column <= high``, for example an absolute date range."""

    kind: Literal["between"]
    column: ColumnRef
    low: Scalar
    high: Scalar


class DateRange(_Strict):
    start: dt.date
    end: dt.date

    @model_validator(mode="after")
    def _start_not_after_end(self) -> "DateRange":
        if self.start > self.end:
            raise ValueError("start must not be after end")
        return self


class RelativeDateFilter(_Strict):
    """"The last ``amount`` ``unit``s", for example the last 90 days.

    ``resolved`` is empty in the planner's draft. Deterministic code fills in the absolute
    dates before compiling, and they are recorded with the plan.
    """

    kind: Literal["relative_date"]
    column: ColumnRef
    last: StrictInt = Field(ge=1, le=10000)
    unit: TimeUnit
    resolved: DateRange | None = None


Filter = Annotated[
    Union[CompareFilter, InFilter, BetweenFilter, RelativeDateFilter],
    Field(discriminator="kind"),
]


# --- aggregations ------------------------------------------------------------------------

class AggregateMeasure(_Strict):
    """An aggregate over one column. ``count`` with no column counts rows."""

    kind: Literal["aggregate"]
    function: AggregateFunction
    column: ColumnRef | None = None
    alias: Name

    @model_validator(mode="after")
    def _column_needed(self) -> "AggregateMeasure":
        if self.column is None and self.function != "count":
            raise ValueError(f"'{self.function}' needs a column")
        return self


class MetricMeasure(_Strict):
    """A metric declared in the semantic layer, by name (H8)."""

    kind: Literal["metric"]
    name: Name
    alias: Name


class TermMeasure(_Strict):
    """A business term declared in the semantic layer, by name, for example *active customer* (H8)."""

    kind: Literal["term"]
    name: Name
    alias: Name


Measure = Annotated[
    Union[AggregateMeasure, MetricMeasure, TermMeasure],
    Field(discriminator="kind"),
]


# --- grouping, sorting, top-N ------------------------------------------------------------

class TimeBucket(_Strict):
    """Group one date column into buckets. The bucket is an output column named ``alias``."""

    column: ColumnRef
    unit: TimeUnit
    alias: Name


class Sort(_Strict):
    """Sort by a column, or by the alias of an aggregation or the time bucket. Exactly one."""

    column: ColumnRef | None = None
    alias: Name | None = None
    direction: SortDirection = "asc"

    @model_validator(mode="after")
    def _exactly_one_key(self) -> "Sort":
        if (self.column is None) == (self.alias is None):
            raise ValueError("give exactly one of 'column' or 'alias'")
        return self


# --- the plan ----------------------------------------------------------------------------

class QueryPlan(_Strict):
    """One query plan. Version :data:`IR_VERSION`."""

    ir_version: Literal[1]
    source_table: Name
    joins: list[Name] = Field(default_factory=list)
    columns: list[ColumnRef] = Field(default_factory=list)
    aggregations: list[Measure] = Field(default_factory=list)
    filters: list[Filter] = Field(default_factory=list)
    group_by: list[ColumnRef] = Field(default_factory=list)
    time_bucket: TimeBucket | None = None
    order_by: list[Sort] = Field(default_factory=list)
    limit: StrictInt | None = Field(default=None, ge=1, le=MAX_TOP_N)

    @model_validator(mode="after")
    def _structure(self) -> "QueryPlan":
        # Messages start with "<field>: " so _issues can report the field that is wrong.
        if not (self.columns or self.aggregations or self.time_bucket):
            raise ValueError(
                "columns: the plan selects nothing; give columns, aggregations or a time_bucket"
            )

        named = [(f"aggregations.{i}.alias", m.alias) for i, m in enumerate(self.aggregations)]
        if self.time_bucket is not None:
            named.append(("time_bucket.alias", self.time_bucket.alias))
        seen: set[str] = set()
        for field, alias in named:
            key = alias.casefold()
            if key in seen:
                raise ValueError(f"{field}: this alias is already used")
            seen.add(key)

        for index, sort in enumerate(self.order_by):
            if sort.alias is not None and sort.alias.casefold() not in seen:
                raise ValueError(
                    f"order_by.{index}.alias: does not name an aggregation or the time_bucket"
                )

        joins: set[str] = set()
        for index, join in enumerate(self.joins):
            if join.casefold() in joins:
                raise ValueError(f"joins.{index}: this join is already listed")
            joins.add(join.casefold())
        return self


# --- reading plans, with precise errors --------------------------------------------------

class PlanIssue(BaseModel):
    """One problem in a plan: which field, and what is wrong with it."""

    model_config = ConfigDict(frozen=True)

    field: str
    problem: str


class PlanSchemaError(ValueError):
    """The input is not a valid query plan. ``issues`` lists every problem found."""

    def __init__(self, issues: list[PlanIssue]):
        self.issues = issues
        super().__init__("; ".join(f"{i.field}: {i.problem}" for i in issues) or "invalid plan")


_UNION_TAGS = {
    "compare", "in", "between", "relative_date", "aggregate", "metric", "term",
}


_SCALAR_TAGS = {"bool", "int", "float", "str"}
_SCALAR_PROBLEM = "must be one literal value: true or false, a number or text"
_ROOT_FIELD = re.compile(r"^([a-z_]+(?:\.[a-z_0-9]+)*): (.+)$", re.DOTALL)


def _field_path(loc: tuple[Any, ...]) -> str:
    # Pydantic puts the union member's tag into the location; it is not a field name.
    parts = [str(p) for p in loc if not (isinstance(p, str) and p in _UNION_TAGS)]
    return ".".join(parts) or "(plan)"


def _issues(exc: ValidationError) -> list[PlanIssue]:
    issues: list[PlanIssue] = []
    for error in exc.errors(include_url=False, include_input=False, include_context=False):
        loc = tuple(error["loc"])
        if error["type"] == "extra_forbidden":
            problem = "unknown field; the query plan does not support it"
        elif error["type"] == "string_pattern_mismatch":
            problem = _NAME_PROBLEM
        elif loc and loc[-1] in _SCALAR_TAGS:
            # A Scalar failed every member of its union: report it once, as one problem.
            loc = loc[:-1]
            problem = _SCALAR_PROBLEM
        else:
            problem = error["msg"].removeprefix("Value error, ")
        field = _field_path(loc)
        if not loc:
            match = _ROOT_FIELD.match(problem)
            if match:
                field, problem = match.group(1), match.group(2)
        issue = PlanIssue(field=field, problem=problem)
        if issue not in issues:
            issues.append(issue)
    return issues


def parse_plan(data: Any) -> QueryPlan:
    """Validate a decoded JSON object as a plan, or raise :class:`PlanSchemaError`."""
    try:
        return QueryPlan.model_validate(data)
    except ValidationError as exc:
        raise PlanSchemaError(_issues(exc)) from None


def parse_plan_json(text: str | bytes) -> QueryPlan:
    """Validate JSON text as a plan, or raise :class:`PlanSchemaError`."""
    try:
        return QueryPlan.model_validate_json(text)
    except ValidationError as exc:
        raise PlanSchemaError(_issues(exc)) from None


def plan_to_json(plan: QueryPlan) -> str:
    """The plan as JSON. ``parse_plan_json(plan_to_json(p)) == p``."""
    return plan.model_dump_json()


def plan_json_schema() -> dict[str, Any]:
    """The JSON Schema of a plan, for the provider's ``complete_json(prompt, schema)``."""
    schema = QueryPlan.model_json_schema()
    schema["title"] = f"QueryPlan v{IR_VERSION}"
    return schema
