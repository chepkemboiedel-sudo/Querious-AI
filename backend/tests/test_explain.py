"""Issue #22 (TMP-13): templated summary and explanations (RC-03, RC-13, DD-04; H1, H5, H9; POLICY P-8, E-1)."""

from __future__ import annotations

import ast
import datetime as dt
import re
from decimal import Decimal
from pathlib import Path

import pytest

from app.pipeline import explain, loader
from app.pipeline.compiler import compile_plan
from app.pipeline.executor import QueryResult, run_select
from app.pipeline.explain import (
    FAILED_MESSAGE,
    NO_ROWS_MESSAGE,
    TRUNCATED_NOTE,
    explain_plan,
    format_value,
    summarize,
)
from app.pipeline.ir import parse_plan
from app.pipeline.validator import validate_plan

TODAY = dt.date(2026, 3, 31)


def O(column: str) -> dict:
    return {"table": "orders", "column": column}


def C(column: str) -> dict:
    return {"table": "customers", "column": column}


TOTAL = {"kind": "aggregate", "function": "sum", "column": O("amount"), "alias": "total sales"}


@pytest.fixture
def sample():
    loader.load_sample()
    return loader.active_dataset().tables, loader.active_semantic_layer()


def build(sample, plan: dict):
    tables, layer = sample
    validated = validate_plan(plan, tables, layer)
    return validated, compile_plan(validated, layer, today=TODAY)


def result(columns, rows, *, truncated=False) -> QueryResult:
    return QueryResult(columns=tuple(columns), rows=list(rows), row_count=len(rows),
                       truncated=truncated, elapsed_ms=1, purpose="answer")


# --- headline and summary templates, from plan + result fixtures -------------------------

def test_single_measure(sample) -> None:
    v, c = build(sample, {"ir_version": 1, "source_table": "orders", "aggregations": [TOTAL]})
    s = summarize(v, c, result(["total sales"], [(12345.5,)]))
    assert s.status == "answered" and s.message is None
    assert s.headline == "total sales: 12,345.50"
    assert s.summary == "For the orders rows that match your question, total sales is 12,345.50."


def test_several_measures(sample) -> None:
    v, c = build(sample, {"ir_version": 1, "source_table": "orders", "aggregations": [
        TOTAL, {"kind": "aggregate", "function": "count", "alias": "orders"}]})
    s = summarize(v, c, result(["total sales", "orders"], [(Decimal("10.5"), 3)]))
    assert s.headline == "total sales: 10.50"
    assert s.summary == "For the orders rows that match your question, total sales is 10.50 and orders is 3."


def test_grouped_result_names_the_highest_and_lowest(sample) -> None:
    v, c = build(sample, {"ir_version": 1, "source_table": "orders", "columns": [O("category")],
                          "group_by": [O("category")], "aggregations": [TOTAL]})
    s = summarize(v, c, result(["category", "total sales"],
                               [("Books", 120.0), ("Toys", 300.25), ("Garden", 40.0)]))
    assert s.headline == "Highest total sales: Toys (300.25)"
    assert s.summary == ("total sales by category: the highest is Toys (300.25) "
                         "and the lowest is Garden (40.00).")


def test_top_n_and_truncation_say_among_the_rows_shown(sample) -> None:
    v, c = build(sample, {"ir_version": 1, "source_table": "orders", "columns": [O("category")],
                          "group_by": [O("category")], "aggregations": [TOTAL],
                          "order_by": [{"alias": "total sales", "direction": "desc"}], "limit": 2})
    s = summarize(v, c, result(["category", "total sales"], [("Toys", 9), ("Books", 4)], truncated=True))
    assert "among the rows shown" in s.summary
    assert s.message == TRUNCATED_NOTE


def test_time_bucket_and_single_group(sample) -> None:
    v, c = build(sample, {"ir_version": 1, "source_table": "orders",
                          "time_bucket": {"column": O("order_date"), "unit": "month", "alias": "month"},
                          "aggregations": [{"kind": "aggregate", "function": "count", "alias": "orders"}]})
    s = summarize(v, c, result(["month", "orders"], [(dt.date(2026, 1, 1), 7)]))
    assert s.headline == "orders for 2026-01-01: 7"
    assert s.summary == "orders by month of order_date: 2026-01-01 has 7."


def test_plain_rows_have_no_numbers_in_the_summary(sample) -> None:
    v, c = build(sample, {"ir_version": 1, "source_table": "orders", "columns": [O("category"), O("amount")]})
    s = summarize(v, c, result(["category", "amount"], [("Books", 12.0)]))
    assert s.headline == "Matching rows from orders"
    assert s.summary == "The table lists category and amount for the rows that match your question."


def test_groups_with_no_value_say_so(sample) -> None:
    v, c = build(sample, {"ir_version": 1, "source_table": "orders", "columns": [O("category")],
                          "group_by": [O("category")], "aggregations": [TOTAL]})
    s = summarize(v, c, result(["category", "total sales"], [("Books", None), ("Toys", None)]))
    assert s.headline == "total sales: no value in any group"


# --- every number in a summary appears in the result set (RC-03, H5) ---------------------

DIGIT = re.compile(r"\d")


def numbers_not_from_result(text: str, res: QueryResult, names: list[str]) -> str:
    """``text`` with every result value and every plan name removed; any digit left is unproven."""
    pieces = sorted({format_value(cell) for row in res.rows for cell in row} | set(names), key=len, reverse=True)
    for piece in pieces:
        text = text.replace(piece, " ")
    return text


def plan_names(plan: dict) -> list[str]:
    found: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in {"table", "column", "alias", "name", "source_table"} and isinstance(value, str):
                    found.append(value)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
    walk(plan)
    return found


SAMPLE_PLANS = {
    "term": {"ir_version": 1, "source_table": "customers",
             "aggregations": [{"kind": "term", "name": "active customer", "alias": "active customers"}]},
    "total": {"ir_version": 1, "source_table": "orders", "aggregations": [
        TOTAL, {"kind": "aggregate", "function": "avg", "column": O("amount"), "alias": "average order"},
        {"kind": "aggregate", "function": "count_distinct", "column": O("customer_id"), "alias": "buyers"}]},
    "top categories": {"ir_version": 1, "source_table": "orders", "columns": [O("category")],
                       "group_by": [O("category")], "aggregations": [TOTAL],
                       "filters": [{"kind": "relative_date", "column": O("order_date"), "last": 12, "unit": "month"}],
                       "order_by": [{"alias": "total sales", "direction": "desc"}], "limit": 3},
    "by month": {"ir_version": 1, "source_table": "orders",
                 "time_bucket": {"column": O("order_date"), "unit": "month", "alias": "month"},
                 "aggregations": [{"kind": "aggregate", "function": "count", "alias": "orders"}]},
    "by city": {"ir_version": 1, "source_table": "orders", "joins": ["orders_to_customers"],
                "columns": [C("city")], "group_by": [C("city")],
                "aggregations": [{"kind": "aggregate", "function": "max", "column": O("amount"),
                                  "alias": "largest order"}]},
    "rows": {"ir_version": 1, "source_table": "orders", "columns": [O("order_id"), O("amount")],
             "order_by": [{"column": O("amount"), "direction": "desc"}], "limit": 5},
}


@pytest.mark.parametrize("name", list(SAMPLE_PLANS))
def test_every_number_in_the_summary_appears_in_the_result_set(sample, name: str) -> None:
    plan = SAMPLE_PLANS[name]
    v, c = build(sample, plan)
    res = run_select(c.sql)
    assert res.row_count > 0
    s = summarize(v, c, res)
    for text in (s.headline, s.summary):
        left = numbers_not_from_result(text, res, plan_names(plan))
        assert not DIGIT.search(left), (text, left)


def test_the_number_check_catches_a_number_that_is_not_in_the_result(sample) -> None:
    v, c = build(sample, SAMPLE_PLANS["total"])
    res = run_select(c.sql)
    made_up = summarize(v, c, res).summary + " That is 42 more than last year."
    assert DIGIT.search(numbers_not_from_result(made_up, res, plan_names(SAMPLE_PLANS["total"])))


def test_plan_numbers_stay_out_of_the_headline_and_summary(sample) -> None:
    # The top-N (3) and the 12-month window are in "How I read", not in the summary.
    plan = SAMPLE_PLANS["top categories"]
    v, c = build(sample, plan)
    res = result(["category", "total sales"], [("Toys", 5.0), ("Books", 4.0)])
    s = summarize(v, c, res)
    for text in (s.headline, s.summary):
        assert not DIGIT.search(numbers_not_from_result(text, res, plan_names(plan)))
    assert any("top 3" in line for line in explain_plan(v, c).how_i_read)


# --- failed and empty runs (required H5 test, POLICY P-8) --------------------------------

def test_a_failed_run_gives_no_numeric_summary(sample) -> None:
    v, c = build(sample, SAMPLE_PLANS["total"])
    s = summarize(v, c, None)
    assert (s.status, s.headline, s.summary, s.message) == ("failed", None, None, FAILED_MESSAGE)
    assert not DIGIT.search(FAILED_MESSAGE)


def test_an_empty_result_says_no_rows_matched_and_gives_no_number(sample) -> None:
    plan = dict(SAMPLE_PLANS["total"], filters=[{"kind": "compare", "column": O("amount"), "op": ">",
                                                  "value": 10 ** 9}])
    v, c = build(sample, plan)
    res = run_select(c.sql)
    assert res.rows == [(None, None, 0)]  # aggregates over no rows: one row of empties
    for run in (res, result(res.columns, [])):
        s = summarize(v, c, run)
        assert (s.status, s.headline, s.summary, s.message) == ("empty", None, None, NO_ROWS_MESSAGE)
    assert "no rows matched" in NO_ROWS_MESSAGE.lower() and not DIGIT.search(NO_ROWS_MESSAGE)


def test_a_metric_that_sums_to_zero_is_a_value_not_an_empty_result(tmp_path) -> None:
    # Review finding: only counts can signal "no rows matched"; a sum of 0 is a real number.
    from app.semantic.loader import load_section
    from test_validator import REPO_LAYER, SAMPLE_SCHEMA, SAMPLE_TABLES
    path = tmp_path / "semantic_layer.yaml"
    path.write_text(REPO_LAYER.read_text(encoding="utf-8") + """
    metrics:
      - name: total order amount
        description: The sum of the amount of every order.
        aggregation: sum
        column: orders.amount
      - name: order count
        description: The number of orders.
        aggregation: count
        column: orders.order_id
""", encoding="utf-8")
    layer = load_section("sample", SAMPLE_SCHEMA, path)

    def run(name: str, value):
        v = validate_plan({"ir_version": 1, "source_table": "orders",
                           "aggregations": [{"kind": "metric", "name": name, "alias": "m"}]},
                          SAMPLE_TABLES, layer)
        return summarize(v, compile_plan(v, layer, today=TODAY), result(["m"], [(value,)]))

    zero_sum = run("total order amount", 0.0)
    assert (zero_sum.status, zero_sum.headline) == ("answered", "m: 0.00")
    assert run("order count", 0).status == "empty"


def test_a_grouped_query_with_no_matching_rows_is_empty(sample) -> None:
    plan = dict(SAMPLE_PLANS["top categories"],
                filters=[{"kind": "compare", "column": O("status"), "op": "=", "value": "no such status"}])
    v, c = build(sample, plan)
    s = summarize(v, c, run_select(c.sql))
    assert (s.status, s.headline, s.summary) == ("empty", None, None)


# --- "How I read your question" and the plain-English plan (H9) ---------------------------

def test_how_i_read_and_plan_steps_for_a_term(sample) -> None:
    v, c = build(sample, SAMPLE_PLANS["term"])
    e = explain_plan(v, c)
    assert e.how_i_read == (
        "Uses the orders table through the declared link 'orders_to_customers': "
        "Each order belongs to the customer with the same customer_id.",
        "Calculates the number of 'active customer' (A customer with an order in the last 90 days), "
        "shown as 'active customers'.",
        "'active customer' means what the business definition says: "
        "A customer with an order in the last 90 days.",
        "Term dates: 'active customer' uses 31 December 2025 to 31 March 2026.",
    )
    assert e.plan_steps == (
        "Start from the customers table.",
        "Combine it with the orders table: Each order belongs to the customer with the same customer_id.",
        "Calculate the number of 'active customer' (A customer with an order in the last 90 days) "
        "as 'active customers'.",
    )


def test_how_i_read_and_plan_steps_for_filters_grouping_sort_and_top_n(sample) -> None:
    plan = dict(SAMPLE_PLANS["top categories"])
    plan["filters"] = plan["filters"] + [
        {"kind": "in", "column": O("status"), "values": ["completed", "shipped"]}]
    v, c = build(sample, plan)
    e = explain_plan(v, c)
    where = ("order_date is in the last 12 months, from 31 March 2025 to 31 March 2026; "
             "and status is one of 'completed' or 'shipped'")
    assert e.how_i_read == (
        "Calculates the total of amount, shown as 'total sales'.",
        f"Only rows where {where}.",
        "Broken down by category.",
        "Sorted by 'total sales', highest first.",
        "Shows the top 3 rows.",
    )
    assert e.plan_steps == (
        "Start from the orders table.",
        f"Keep only the rows where {where}.",
        "Group the rows by category.",
        "Calculate the total of amount as 'total sales'.",
        "Sort by 'total sales', highest first.",
        "Keep the top 3 rows.",
    )


@pytest.mark.parametrize(("flt", "text"), [
    ({"kind": "compare", "column": O("amount"), "op": ">=", "value": 10}, "amount is at least 10"),
    ({"kind": "compare", "column": O("status"), "op": "!=", "value": "void"}, "status is not 'void'"),
    ({"kind": "in", "column": O("status"), "values": ["paid"]}, "status is 'paid'"),
    ({"kind": "between", "column": O("order_date"), "low": "2026-01-01", "high": "2026-01-31"},
     "order_date is between '2026-01-01' and '2026-01-31'"),
    ({"kind": "relative_date", "column": O("order_date"), "last": 1, "unit": "week"},
     "order_date is in the last 1 week, from 24 March 2026 to 31 March 2026"),
])
def test_each_filter_template(sample, flt: dict, text: str) -> None:
    v, c = build(sample, {"ir_version": 1, "source_table": "orders", "columns": [O("amount")], "filters": [flt]})
    assert explain_plan(v, c).how_i_read[-1] == f"Only rows where {text}."


@pytest.mark.parametrize(("measure", "text"), [
    ({"kind": "aggregate", "function": "avg", "column": O("amount"), "alias": "a"}, "the average of amount"),
    ({"kind": "aggregate", "function": "min", "column": O("amount"), "alias": "a"}, "the lowest amount"),
    ({"kind": "aggregate", "function": "max", "column": O("amount"), "alias": "a"}, "the highest amount"),
    ({"kind": "aggregate", "function": "count", "alias": "a"}, "the number of orders rows"),
    ({"kind": "aggregate", "function": "count", "column": O("amount"), "alias": "a"},
     "the number of rows with a amount value"),
    ({"kind": "aggregate", "function": "count_distinct", "column": O("category"), "alias": "a"},
     "the number of different category values"),
])
def test_each_measure_template(sample, measure: dict, text: str) -> None:
    v, c = build(sample, {"ir_version": 1, "source_table": "orders", "aggregations": [measure]})
    assert explain_plan(v, c).how_i_read[0] == f"Calculates {text}, shown as 'a'."


def test_the_explanation_follows_the_plan_that_ran(sample) -> None:
    v, c = build(sample, SAMPLE_PLANS["total"])
    _, other = build(sample, SAMPLE_PLANS["by month"])
    with pytest.raises(ValueError):
        explain_plan(v, other)
    with pytest.raises(TypeError):
        explain_plan(parse_plan(SAMPLE_PLANS["total"]), c)
    with pytest.raises(ValueError):
        summarize(v, c, result(["only one column"], [(1,)]))


# --- plain business language (RC-13, POLICY E-1) ------------------------------------------

FORBIDDEN_WORDS = re.compile(r"\b(correct|correctly|guaranteed?|confidence|accuracy|accurate|certain)\b", re.I)
SQL_LOOK = re.compile(r"\b(SELECT|FROM|WHERE|GROUP BY|ORDER BY|JOIN|COUNT|SUM|AVG|DISTINCT|FILTER|LIMIT|CAST)\b|\"")


def all_texts(sample) -> list[str]:
    texts = [NO_ROWS_MESSAGE, FAILED_MESSAGE, TRUNCATED_NOTE]
    for plan in SAMPLE_PLANS.values():
        v, c = build(sample, plan)
        e = explain_plan(v, c)
        s = summarize(v, c, run_select(c.sql))
        texts += list(e.how_i_read) + list(e.plan_steps) + [s.headline, s.summary, s.message or ""]
    return texts


def test_text_is_plain_language_with_no_sql_and_no_over_claiming(sample) -> None:
    for text in all_texts(sample):
        assert not FORBIDDEN_WORDS.search(text), text
        assert not SQL_LOOK.search(text), text


# --- no model, no query --------------------------------------------------------------------

def test_explain_imports_nothing_from_the_llm_package() -> None:
    tree = ast.parse(Path(explain.__file__).read_text(encoding="utf-8"))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not {m for m in imported if m == "app.llm" or m.startswith("app.llm.")}
    assert not {m for m in imported if m.split(".")[0] in {"anthropic", "openai", "google", "duckdb"}}


def test_explaining_runs_no_query(sample, execution_spy) -> None:
    v, c = build(sample, SAMPLE_PLANS["top categories"])
    res = result(["category", "total sales"], [("Toys", 1.0), ("Books", 2.0)])
    explain_plan(v, c)
    summarize(v, c, res)
    execution_spy.assert_nothing_ran()
