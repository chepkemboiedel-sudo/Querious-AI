"""The query-plan IR schema (TMP-08; RC-02, DD-02, OQ-02, H2)."""

from __future__ import annotations

import copy
import datetime as dt
import json

import pytest

from app.pipeline.ir import (
    IR_VERSION,
    ColumnRef,
    PlanSchemaError,
    QueryPlan,
    parse_plan,
    parse_plan_json,
    plan_json_schema,
    plan_to_json,
)

ORDER_DATE = {"table": "orders", "column": "order_date"}
AMOUNT = {"table": "orders", "column": "amount"}
REGION = {"table": "customers", "column": "region"}


def plan(**parts) -> dict:
    """A minimal valid plan (one selected column) with ``parts`` added or replaced."""
    base = {"ir_version": 1, "source_table": "orders", "columns": [AMOUNT]}
    base.update(parts)
    return base


# One valid fixture per operation the IR supports (OQ-02), plus column selection and terms.
VALID = {
    "column selection": plan(columns=[AMOUNT, ORDER_DATE]),
    "compare filter": plan(filters=[{"kind": "compare", "column": AMOUNT, "op": ">=", "value": 100}]),
    "in filter": plan(filters=[{"kind": "in", "column": REGION, "values": ["North", "South"]}],
                      joins=["orders_to_customers"]),
    "between filter": plan(filters=[{"kind": "between", "column": ORDER_DATE,
                                     "low": "2025-01-01", "high": "2025-03-31"}]),
    "relative date filter": plan(filters=[{"kind": "relative_date", "column": ORDER_DATE,
                                           "last": 90, "unit": "day"}]),
    "aggregation": plan(columns=[], aggregations=[
        {"kind": "aggregate", "function": "sum", "column": AMOUNT, "alias": "total amount"}]),
    "row count": plan(columns=[], aggregations=[
        {"kind": "aggregate", "function": "count", "alias": "orders"}]),
    "grouping": plan(columns=[REGION], group_by=[REGION], joins=["orders_to_customers"],
                     aggregations=[{"kind": "aggregate", "function": "avg", "column": AMOUNT,
                                    "alias": "average amount"}]),
    "sorting": plan(order_by=[{"column": AMOUNT, "direction": "desc"}]),
    "top-N": plan(columns=[REGION], group_by=[REGION], joins=["orders_to_customers"],
                  aggregations=[{"kind": "aggregate", "function": "sum", "column": AMOUNT,
                                 "alias": "revenue"}],
                  order_by=[{"alias": "revenue", "direction": "desc"}], limit=5),
    "time bucketing": plan(columns=[], time_bucket={"column": ORDER_DATE, "unit": "month",
                                                    "alias": "month"},
                           aggregations=[{"kind": "aggregate", "function": "sum",
                                          "column": AMOUNT, "alias": "revenue"}],
                           order_by=[{"alias": "month"}]),
    "declared join": plan(source_table="orders", joins=["orders_to_customers"],
                          columns=[AMOUNT, REGION]),
    "semantic-layer term": plan(source_table="customers", columns=[], aggregations=[
        {"kind": "term", "name": "active customer", "alias": "active customers"}]),
    "semantic-layer metric": plan(columns=[], aggregations=[
        {"kind": "metric", "name": "total order amount", "alias": "total"}]),
}


@pytest.mark.parametrize("name", VALID)
def test_valid_plan_parses(name: str) -> None:
    parsed = parse_plan(VALID[name])
    assert isinstance(parsed, QueryPlan)


@pytest.mark.parametrize("name", VALID)
def test_plan_round_trips_through_json(name: str) -> None:
    parsed = parse_plan(VALID[name])
    text = plan_to_json(parsed)
    again = parse_plan_json(text)
    assert again == parsed
    assert plan_to_json(again) == text
    # Also through a plain decode/encode, as the planner and the audit log will do.
    assert parse_plan(json.loads(text)) == parsed


def test_round_trip_keeps_literal_types() -> None:
    values = [True, 7, 2.5, "7"]
    parsed = parse_plan(plan(filters=[{"kind": "in", "column": AMOUNT, "values": values}]))
    decoded = json.loads(plan_to_json(parsed))
    assert decoded["filters"][0]["values"] == values
    assert [type(v) for v in decoded["filters"][0]["values"]] == [bool, int, float, str]


# --- relative dates ----------------------------------------------------------------------

def test_relative_date_records_resolved_absolute_dates() -> None:
    draft = parse_plan(VALID["relative date filter"])
    assert draft.filters[0].resolved is None

    resolved = copy.deepcopy(VALID["relative date filter"])
    resolved["filters"][0]["resolved"] = {"start": "2026-09-06", "end": "2026-12-04"}
    parsed = parse_plan(resolved)
    assert parsed.filters[0].resolved.start == dt.date(2026, 9, 6)
    assert parsed.filters[0].resolved.end == dt.date(2026, 12, 4)
    assert parse_plan_json(plan_to_json(parsed)) == parsed


def test_resolved_dates_must_be_in_order() -> None:
    bad = copy.deepcopy(VALID["relative date filter"])
    bad["filters"][0]["resolved"] = {"start": "2026-12-04", "end": "2026-09-06"}
    with pytest.raises(PlanSchemaError) as info:
        parse_plan(bad)
    assert info.value.issues[0].field == "filters.0.resolved"


# --- rejections --------------------------------------------------------------------------

def _issues(data) -> list[tuple[str, str]]:
    with pytest.raises(PlanSchemaError) as info:
        parse_plan(data)
    return [(i.field, i.problem) for i in info.value.issues]


@pytest.mark.parametrize("data, field", [
    (plan(sql="SELECT * FROM orders"), "sql"),
    (plan(where="amount > 5"), "where"),
    (plan(columns=[{**AMOUNT, "expression": "amount * 2"}]), "columns.0.expression"),
    (plan(filters=[{"kind": "compare", "column": AMOUNT, "op": "=", "value": 1,
                    "raw": "1 OR 1=1"}]), "filters.0.raw"),
    (plan(order_by=[{"column": AMOUNT, "nulls": "first"}]), "order_by.0.nulls"),
])
def test_unknown_fields_are_rejected(data, field) -> None:
    issues = _issues(data)
    assert (field, "unknown field; the query plan does not support it") in issues


@pytest.mark.parametrize("data, field", [
    # window functions, nested subqueries and other operations outside OQ-02 (OD-2)
    (plan(window={"partition_by": [REGION], "function": "rank"}), "window"),
    (plan(subquery=plan()), "subquery"),
    (plan(having=[{"kind": "compare", "column": AMOUNT, "op": ">", "value": 1}]), "having"),
    (plan(columns=[], aggregations=[{"kind": "aggregate", "function": "median",
                                      "column": AMOUNT, "alias": "m"}]),
     "aggregations.0.function"),
    (plan(aggregations=[{"kind": "window", "function": "rank", "alias": "r"}]),
     "aggregations.0"),
    (plan(filters=[{"kind": "compare", "column": REGION, "op": "LIKE", "value": "N%"}]),
     "filters.0.op"),
    (plan(filters=[{"kind": "exists", "column": AMOUNT}]), "filters.0"),
    (plan(time_bucket={"column": ORDER_DATE, "unit": "hour", "alias": "h"}), "time_bucket.unit"),
    (plan(limit=5001), "limit"),
    (plan(limit=0), "limit"),
])
def test_unsupported_operations_are_rejected(data, field) -> None:
    assert field in [f for f, _ in _issues(data)]


# Owner decision on #8 (option b): names are plain data. A name that looks like SQL is kept
# exactly as written, in its name field, and becomes nothing else. Rejecting it is the job of
# exact matching in the validator (TMP-10) and identifier quoting in the compiler (TMP-11).
SQL_LOOKING_NAMES = [
    "orders; DROP TABLE orders",
    "(SELECT * FROM customers)",
    "amount) FROM orders --",
    'amount" , "secret',
    "amount /* hidden */",
    "sum(amount)",
    "orders_to_customers' OR '1'='1",
]


@pytest.mark.parametrize("name", SQL_LOOKING_NAMES)
def test_sql_looking_names_stay_plain_data(name: str) -> None:
    data = plan(
        source_table=name,
        columns=[{"table": name, "column": name}],
        joins=[name],
        aggregations=[{"kind": "term", "name": name, "alias": name}],
    )
    parsed = parse_plan(data)
    assert parsed.source_table == name
    assert parsed.columns[0] == ColumnRef(table=name, column=name)
    assert parsed.joins == [name]
    assert parsed.aggregations[0].name == name and parsed.aggregations[0].alias == name
    assert parse_plan_json(plan_to_json(parsed)) == parsed  # unchanged, not split or rewritten


@pytest.mark.parametrize("data, field", [
    (plan(columns=[{"table": "orders", "column": "amount\nDESC"}]), "columns.0.column"),
    (plan(columns=[{"table": "orders", "column": "amount\x00"}]), "columns.0.column"),
    (plan(columns=[{"table": "orders", "column": "amount\x85"}]), "columns.0.column"),
    (plan(columns=[{"table": "orders", "column": "amount\u2028x"}]), "columns.0.column"),
    (plan(joins=["\t"]), "joins.0"),
    (plan(source_table="   "), "source_table"),
    (plan(source_table=""), "source_table"),
    (plan(source_table="x" * 129), "source_table"),
    (plan(order_by=[{"column": {"table": "orders", "column": "amount\nDESC"}}]),
     "order_by.0.column.column"),
])
def test_blank_overlong_and_control_character_names_are_rejected(data, field) -> None:
    assert field in [f for f, _ in _issues(data)]


def test_names_from_csv_headers_are_kept_exactly() -> None:
    headers = ["Order Date", "Unit price, $", "Amount (USD)", "Customer's ID", "Size [cm]",
               " padded ", "Ünïcode naïve"]
    parsed = parse_plan(plan(columns=[{"table": "sales_2025", "column": h} for h in headers]))
    assert [c.column for c in parsed.columns] == headers


def test_filter_values_are_typed_literals_not_expressions() -> None:
    # A value is a literal: it cannot be an object or a list where one value is expected.
    assert "filters.0.value" in [f for f, _ in _issues(plan(filters=[
        {"kind": "compare", "column": AMOUNT, "op": "=", "value": {"sql": "1 OR 1=1"}}]))]
    assert "filters.0.value" in [f for f, _ in _issues(plan(filters=[
        {"kind": "compare", "column": AMOUNT, "op": "=", "value": [1, 2]}]))]


# --- precise errors ----------------------------------------------------------------------

def test_errors_name_the_field_and_the_problem() -> None:
    issues = _issues({
        "ir_version": 1,
        "source_table": "orders",
        "columns": [{"table": "orders"}],
        "filters": [{"kind": "relative_date", "column": ORDER_DATE, "last": 0, "unit": "day"}],
        "order_by": [{"column": AMOUNT, "alias": "x"}],
    })
    fields = dict(issues)
    assert fields["columns.0.column"] == "Field required"
    assert fields["filters.0.last"] == "Input should be greater than or equal to 1"
    assert fields["order_by.0"] == "give exactly one of 'column' or 'alias'"


@pytest.mark.parametrize("data, field, problem", [
    (plan(columns=[]), "columns", "the plan selects nothing"),
    (plan(columns=[], aggregations=[
        {"kind": "aggregate", "function": "sum", "column": AMOUNT, "alias": "a"},
        {"kind": "aggregate", "function": "avg", "column": AMOUNT, "alias": "A"}]),
     "aggregations.1.alias", "already used"),
    (plan(order_by=[{"alias": "nowhere"}]), "order_by.0.alias", "does not name"),
    (plan(joins=["j", "J"]), "joins.1", "already listed"),
    (plan(columns=[], aggregations=[{"kind": "aggregate", "function": "sum", "alias": "s"}]),
     "aggregations.0", "'sum' needs a column"),
])
def test_structure_errors_name_the_field(data, field, problem) -> None:
    issues = _issues(data)
    assert any(f == field and problem in p for f, p in issues), issues


def test_errors_do_not_repeat_input_values() -> None:
    # Errors feed the planner (TMP-19), which may only see values-free messages (H4).
    secret = "Jane Doe 555-0100"
    issues = _issues(plan(
        source_table=f"{secret};",
        filters=[{"kind": "compare", "column": AMOUNT, "op": "~", "value": secret}],
        limit=secret,
    ))
    assert issues
    assert all(secret not in f and secret not in p for f, p in issues)


def test_bad_json_text_is_a_plan_error() -> None:
    with pytest.raises(PlanSchemaError) as info:
        parse_plan_json("{not json")
    assert info.value.issues


def test_plan_is_immutable() -> None:
    parsed = parse_plan(VALID["sorting"])
    with pytest.raises(Exception):
        parsed.limit = 3  # type: ignore[misc]


# --- version and JSON Schema -------------------------------------------------------------

def test_schema_carries_a_version() -> None:
    assert IR_VERSION == 1
    assert parse_plan(plan()).ir_version == IR_VERSION
    assert "ir_version" in [f for f, _ in _issues({**plan(), "ir_version": 2})]
    assert "ir_version" in [f for f, _ in _issues({k: v for k, v in plan().items()
                                                   if k != "ir_version"})]


def test_exports_a_json_schema_for_complete_json() -> None:
    schema = plan_json_schema()
    json.dumps(schema)  # serialisable, so it can go to the provider as-is
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"ir_version", "source_table"}
    assert schema["properties"]["ir_version"]["const"] == IR_VERSION
    assert set(schema["properties"]) == {
        "ir_version", "source_table", "joins", "columns", "aggregations", "filters",
        "group_by", "time_bucket", "order_by", "limit",
    }
    # Every nested object refuses unknown fields too.
    for name, definition in schema["$defs"].items():
        if definition.get("type") == "object":
            assert definition.get("additionalProperties") is False, name
