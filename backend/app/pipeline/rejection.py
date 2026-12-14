"""Early rejection and templated rephrasings (TMP-20, Issue #29; RC-20, US-07, RC-03; H1, H5, H9).

**Early rejection (POLICY P-4, D-5).** Some questions cannot be answered safely from a
dataset at all. They are refused in the *understanding* stage, before the model is called
and before anything is planned, compiled or run, by fixed rules on the question text:

- ``data_change``: a request to change data (delete, update, insert, drop, ...). Querious
  only reads data (D-5, RC-01);
- ``forecast``: a question about the future (will, forecast, predict, next quarter, ...);
- ``causal``: a "why" question, or one asking what caused something;
- ``unsupported``: a request Querious does not do at all: running SQL or code it is given,
  using data from the internet, or sending or exporting results;
- ``unsupported_aggregate``: a summary the plan format cannot express (median, percentile or
  quantile, mode, standard deviation, variance; Issue #90). Without this rule the model
  drafted a plan with a different aggregate, such as the average, and it was answered as if
  it were the one asked for (gold question G42, RISK-04).

The rules are regular expressions, not a model (H1: the model has exactly two jobs). They
are checked in that order, and the first match decides. Missing data (a question about data
the dataset does not have) cannot be seen in the text: it is found when the validator rejects
every plan for naming tables, columns, terms or metrics that do not exist, before anything is
compiled (see :data:`MISSING_DATA_CODES`).

**Rephrasing (POLICY "Honest failure").** Each rejection, and each failure about the
question, comes with a suggestion built from a template and the active dataset's real
columns, never written by a model (H9). :func:`suggest` also returns the plan the suggestion
stands for, and that plan passes the validator, so the suggestion is schema-valid. The
suggestion holds names only, no values from the data (H5).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from app.pipeline.schema_profile import ColumnProfile, TableProfile
from app.semantic.loader import DATE_TYPES, NUMERIC_PREFIXES

RejectionKind = Literal["data_change", "forecast", "causal", "unsupported", "unsupported_aggregate"]

_FLAGS = re.IGNORECASE

#: The rules, in the order they are checked. Each is (kind, rule name, pattern).
RULES: list[tuple[RejectionKind, str, re.Pattern[str]]] = [
    # --- data changes (D-5) -------------------------------------------------------------
    ("data_change", "sql_write",
     re.compile(r"\b(delete\s+from|insert\s+into|update\s+\w+\s+set|drop\s+(table|view|database|schema)"
                r"|alter\s+table|create\s+(table|view|database|schema)|truncate\s+table)\b", _FLAGS)),
    ("data_change", "change_verb",
     re.compile(r"^\W*(please\s+|can\s+you\s+|could\s+you\s+)?(delete|remove|update|insert|drop|"
                r"alter|truncate|rename|modify|overwrite|edit|erase|wipe|purge|clear)\b", _FLAGS)),
    ("data_change", "change_to",
     re.compile(r"^\W*(please\s+|can\s+you\s+|could\s+you\s+)?(change|set|replace)\b.*\b(to|with)\b", _FLAGS)),
    ("data_change", "add_into",
     re.compile(r"^\W*(please\s+|can\s+you\s+|could\s+you\s+)?add\b(?!\s+up\b).*\b(to|into)\s+(the\s+)?"
                r"(table|dataset|data|file|database|list)\b", _FLAGS)),
    # --- forecasting ----------------------------------------------------------------------
    ("forecast", "forecast_word",
     re.compile(r"\b(forecasts?|forecasting|predict|predicts|predicted|prediction|predictions|projected|"
                r"projections?|extrapolate)\b", _FLAGS)),
    ("forecast", "future_tense", re.compile(r"\b(will|won't|shall|going\s+to)\b", _FLAGS)),
    ("forecast", "next_period",
     re.compile(r"\b(next|coming|upcoming|following)\s+(day|week|month|quarter|year|season)s?\b", _FLAGS)),
    ("forecast", "in_the_future", re.compile(r"\bin\s+the\s+future\b", _FLAGS)),
    # --- causal "why" ----------------------------------------------------------------------
    ("causal", "why", re.compile(r"\bwhy\b", _FLAGS)),
    ("causal", "what_caused",
     re.compile(r"\bwhat\s+(caused|causes|drove|drives|led\s+to|leads\s+to)\b", _FLAGS)),
    ("causal", "cause_of", re.compile(r"\b(the\s+)?(cause|causes|root\s+cause)\s+of\b", _FLAGS)),
    # --- otherwise unsupported ------------------------------------------------------------------
    ("unsupported", "run_given_code",
     re.compile(r"\b(run|execute)\s+(this|the\s+following|my)\s+(sql|query|code|script|statement)\b", _FLAGS)),
    ("unsupported", "outside_data",
     re.compile(r"\b(on|from|search)\s+(the\s+)?(internet|web|online)\b|\bsearch\s+online\b|\bgoogle\s+it\b",
                _FLAGS)),
    ("unsupported", "send_or_export",
     re.compile(r"\b(send|e-?mail)\s+(it|this|that|them|the\s+\w+)\s+to\b|\bexport\b.*\b(to|as)\s+"
                r"(excel|csv|pdf|a\s+file|file)\b", _FLAGS)),
    # --- summaries the plan format cannot express (OD-2: no IR extension; Issue #90) ------------
    ("unsupported_aggregate", "median_or_quantile",
     re.compile(r"\b(medians?|percentiles?|quantiles?|quartiles?|deciles?|interquartile)\b", _FLAGS)),
    ("unsupported_aggregate", "spread",
     re.compile(r"\b(standard\s+deviations?|std\.?\s*devs?|stdevs?|variances?)\b", _FLAGS)),
    # "mode" only as the statistic: "mode of payment" or "dark mode" are not refused.
    ("unsupported_aggregate", "statistical_mode",
     re.compile(r"\b(statistical\s+mode|modal\s+(value|amount)|mode\s+value|"
                r"mode\s+of\s+(the\s+)?(\w+\s+)?(amounts?|values?|prices?|scores?|totals?|quantit(y|ies)))\b",
                _FLAGS)),
]

#: Validator issue codes meaning the plan asks for data the dataset does not have.
MISSING_DATA_CODES = frozenset({"unknown_table", "unknown_column", "unknown_term", "unknown_metric"})


@dataclass(frozen=True)
class Rejection:
    kind: RejectionKind
    rule: str


def reject_early(question: str) -> Rejection | None:
    """The first rule the question matches, or ``None`` if the question may go on."""
    for kind, rule, pattern in RULES:
        if pattern.search(question):
            return Rejection(kind, rule)
    return None


# --- rephrasing suggestions -----------------------------------------------------------------

@dataclass(frozen=True)
class Suggestion:
    """A templated rephrasing and the plan it stands for (which passes the validator)."""

    text: str
    plan: dict[str, Any]


def _is_id(column: ColumnProfile) -> bool:
    name = column.name.lower()
    return name == "id" or name.endswith("_id") or name.endswith(" id")


def _numeric(column: ColumnProfile) -> bool:
    return column.type.upper().startswith(NUMERIC_PREFIXES) and not _is_id(column)


def _category(column: ColumnProfile) -> bool:
    return column.type.upper() == "VARCHAR" and not _is_id(column)


def _date(column: ColumnProfile) -> bool:
    return column.type.upper() in DATE_TYPES


def _pick(tables: list[TableProfile]) -> tuple[TableProfile, ColumnProfile | None, ColumnProfile | None,
                                                ColumnProfile | None] | None:
    """The table to suggest about: the first with a measurable column, else the first table."""
    if not tables:
        return None
    ranked = sorted(tables, key=lambda t: (not any(_numeric(c) for c in t.columns),
                                           not any(_category(c) for c in t.columns)))
    table = ranked[0]
    first = lambda test: next((c for c in table.columns if test(c)), None)  # noqa: E731
    return table, first(_numeric), first(_category), first(_date)


def suggest(kind: str, tables: list[TableProfile]) -> Suggestion | None:
    """A rephrasing for a rejection or failure of ``kind``, built from the dataset's columns.

    Forecasts get a question about the past year (when the table has a date column); every
    other kind gets a breakdown of a measurable column by a category. ``None`` when there is
    no dataset to suggest from.
    """
    picked = _pick(tables)
    if picked is None:
        return None
    table, number, category, date = picked
    ref = lambda c: {"table": table.name, "column": c.name}  # noqa: E731
    if number is not None:
        measure = {"kind": "aggregate", "function": "sum", "column": ref(number), "alias": f"total {number.name}"}
        what = f"the total {number.name} in {table.name}"
    else:
        measure = {"kind": "aggregate", "function": "count", "alias": f"{table.name} rows"}
        what = f"the number of rows in {table.name}"
    plan: dict[str, Any] = {"ir_version": 1, "source_table": table.name, "aggregations": [measure]}

    if kind == "unsupported_aggregate" and number is not None:
        average = {"kind": "aggregate", "function": "avg", "column": ref(number), "alias": f"average {number.name}"}
        return Suggestion(f"What is the average {number.name} in {table.name}?", {**plan, "aggregations": [average]})
    if kind == "forecast" and date is not None:
        plan["filters"] = [{"kind": "relative_date", "column": ref(date), "last": 1, "unit": "year"}]
        return Suggestion(f"What was {what} over the last year?", plan)
    if category is not None:
        plan["columns"] = [ref(category)]
        plan["group_by"] = [ref(category)]
        return Suggestion(f"What is {what} by {category.name}?", plan)
    return Suggestion(f"What is {what}?", plan)
