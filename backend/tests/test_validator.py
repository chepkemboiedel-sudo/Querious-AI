"""Issue #20 (TMP-10): the plan validator and capability gate (RC-02, RC-05, RC-20, US-07, US-12; H2, H5, H8)."""

from __future__ import annotations

import ast
import io
import json
from pathlib import Path

import duckdb
import pytest

from app.pipeline import executor, loader, validator
from app.pipeline.ir import parse_plan
from app.pipeline.schema_profile import ColumnProfile, TableProfile
from app.pipeline.validator import (
    CAPABILITY_RULES,
    PlanValidationError,
    ValidatedPlan,
    ValidationIssue,
    require_validated,
    validate_plan,
)
from app.semantic.loader import ActiveSemanticLayer, load_section
from app.semantic.schema import DatasetSection

REPO_LAYER = Path(__file__).resolve().parents[2] / "semantic_layer.yaml"

SAMPLE_TABLES = [
    TableProfile("customers", 3, [ColumnProfile("customer_id", "BIGINT"),
                                  ColumnProfile("customer_name", "VARCHAR"),
                                  ColumnProfile("city", "VARCHAR"),
                                  ColumnProfile("segment", "VARCHAR"),
                                  ColumnProfile("signup_date", "DATE")]),
    TableProfile("orders", 5, [ColumnProfile("order_id", "BIGINT"),
                               ColumnProfile("customer_id", "BIGINT"),
                               ColumnProfile("order_date", "DATE"),
                               ColumnProfile("category", "VARCHAR"),
                               ColumnProfile("status", "VARCHAR"),
                               ColumnProfile("amount", "DOUBLE")]),
]
SAMPLE_SCHEMA = {t.name: {c.name: c.type for c in t.columns} for t in SAMPLE_TABLES}

AMOUNT = {"table": "orders", "column": "amount"}
ORDER_DATE = {"table": "orders", "column": "order_date"}
CATEGORY = {"table": "orders", "column": "category"}
CITY = {"table": "customers", "column": "city"}


@pytest.fixture
def sample_layer() -> ActiveSemanticLayer:
    """The repository's semantic layer, sample section (one join, one term)."""
    return load_section("sample", SAMPLE_SCHEMA, REPO_LAYER)


@pytest.fixture
def layer_with_metric(tmp_path: Path) -> ActiveSemanticLayer:
    path = tmp_path / "semantic_layer.yaml"
    path.write_text(REPO_LAYER.read_text(encoding="utf-8") + """
    metrics:
      - name: total order amount
        description: The sum of the amount of every order.
        aggregation: sum
        column: orders.amount
""", encoding="utf-8")
    return load_section("sample", SAMPLE_SCHEMA, path)


@pytest.fixture
def no_section() -> ActiveSemanticLayer:
    """A dataset with no section in semantic_layer.yaml: no terms, metrics or joins."""
    return load_section("other.csv", SAMPLE_SCHEMA, REPO_LAYER)


def plan(**parts) -> dict:
    base = {"ir_version": 1, "source_table": "orders", "columns": [AMOUNT]}
    base.update(parts)
    return base


def only_issue(exc: pytest.ExceptionInfo[PlanValidationError]) -> ValidationIssue:
    assert len(exc.value.issues) == 1, exc.value.issues
    return exc.value.issues[0]


# --- a pass ------------------------------------------------------------------------------

def test_valid_plan_returns_a_validated_plan(sample_layer: ActiveSemanticLayer) -> None:
    result = validate_plan(plan(joins=["orders_to_customers"], columns=[CITY], group_by=[CITY],
                                aggregations=[{"kind": "aggregate", "function": "sum",
                                               "column": AMOUNT, "alias": "revenue"}],
                                filters=[{"kind": "relative_date", "column": ORDER_DATE,
                                          "last": 90, "unit": "day"}],
                                order_by=[{"alias": "revenue", "direction": "desc"}], limit=5),
                           SAMPLE_TABLES, sample_layer)
    assert isinstance(result, ValidatedPlan)
    assert list(result.joins) == ["orders_to_customers"]
    assert result.semantic_version == sample_layer.version


def test_raw_json_is_parsed_and_ir_errors_become_validation_issues(sample_layer) -> None:
    assert isinstance(validate_plan(json.dumps(plan()), SAMPLE_TABLES, sample_layer), ValidatedPlan)
    with pytest.raises(PlanValidationError) as exc:
        validate_plan(plan(window={"over": "amount"}), SAMPLE_TABLES, sample_layer)
    issue = only_issue(exc)
    assert (issue.field, issue.code) == ("window", "invalid_plan")


# --- one fixture per rejection type, asserting the exact error ---------------------------

REJECTIONS = {
    "unknown table": (
        plan(source_table="invoices"),
        ValidationIssue(field="source_table", code="unknown_table", item="invoices",
                        problem="there is no table named 'invoices' in this dataset"),
    ),
    "unknown table in a column": (
        plan(columns=[{"table": "invoices", "column": "amount"}]),
        ValidationIssue(field="columns.0.table", code="unknown_table", item="invoices",
                        problem="there is no table named 'invoices' in this dataset"),
    ),
    "unknown column": (
        plan(columns=[{"table": "orders", "column": "revenue"}]),
        ValidationIssue(field="columns.0.column", code="unknown_column", item="revenue",
                        problem="the table 'orders' has no column named 'revenue'"),
    ),
    "column name differs only in case (exact match)": (
        plan(columns=[{"table": "orders", "column": "Amount"}]),
        ValidationIssue(field="columns.0.column", code="unknown_column", item="Amount",
                        problem="the table 'orders' has no column named 'Amount'"),
    ),
    "table used without a join": (
        plan(columns=[AMOUNT, CITY]),
        ValidationIssue(field="columns.1.table", code="table_not_joined", item="customers",
                        problem="the table 'customers' is used but not joined; add a join declared "
                                "in the semantic layer that brings it in"),
    ),
    "undeclared join": (
        plan(joins=["orders_to_products"]),
        ValidationIssue(field="joins.0", code="undeclared_join", item="orders_to_products",
                        problem="there is no join named 'orders_to_products' declared for this "
                                "dataset in semantic_layer.yaml"),
    ),
    "unknown term": (
        plan(columns=[], aggregations=[{"kind": "term", "name": "loyal customer", "alias": "n"}]),
        ValidationIssue(field="aggregations.0.name", code="unknown_term", item="loyal customer",
                        problem="there is no term named 'loyal customer' declared for this "
                                "dataset in semantic_layer.yaml"),
    ),
    "unknown metric": (
        plan(columns=[], aggregations=[{"kind": "metric", "name": "profit", "alias": "p"}]),
        ValidationIssue(field="aggregations.0.name", code="unknown_metric", item="profit",
                        problem="there is no metric named 'profit' declared for this dataset in "
                                "semantic_layer.yaml"),
    ),
    "sum over text": (
        plan(columns=[], aggregations=[{"kind": "aggregate", "function": "sum",
                                        "column": CATEGORY, "alias": "s"}]),
        ValidationIssue(field="aggregations.0.function", code="unsupported_operation",
                        item="category", problem="'sum' needs a number column, and 'category' is VARCHAR"),
    ),
    "time bucket over a non-date": (
        plan(columns=[], time_bucket={"column": AMOUNT, "unit": "month", "alias": "m"}),
        ValidationIssue(field="time_bucket.column", code="unsupported_operation", item="amount",
                        problem="time buckets need a date column, and 'amount' is DOUBLE"),
    ),
    "relative date over a non-date": (
        plan(filters=[{"kind": "relative_date", "column": CATEGORY, "last": 7, "unit": "day"}]),
        ValidationIssue(field="filters.0.column", code="unsupported_operation", item="category",
                        problem="a relative-date filter needs a date column, and 'category' is VARCHAR"),
    ),
    "filter value of the wrong kind": (
        plan(filters=[{"kind": "compare", "column": AMOUNT, "op": ">", "value": "lots"}]),
        ValidationIssue(field="filters.0", code="unsupported_operation", item="amount",
                        problem="'amount' is DOUBLE, so its filter values must be a number"),
    ),
    "ungrouped column next to an aggregation": (
        plan(columns=[CATEGORY], aggregations=[{"kind": "aggregate", "function": "count",
                                                "alias": "n"}]),
        ValidationIssue(field="columns.0", code="unsupported_operation", item="category",
                        problem="'category' is selected next to an aggregation or time bucket, so "
                                "it must also be in group_by"),
    ),
}


@pytest.mark.parametrize("name", REJECTIONS)
def test_each_rejection_type_gives_its_exact_error(name: str, layer_with_metric) -> None:
    bad, expected = REJECTIONS[name]
    with pytest.raises(PlanValidationError) as exc:
        validate_plan(bad, SAMPLE_TABLES, layer_with_metric)
    assert only_issue(exc) == expected


def test_join_that_does_not_connect_to_the_tables_in_use(tmp_path: Path) -> None:
    tables = SAMPLE_TABLES + [TableProfile("products", 1, [ColumnProfile("sku", "VARCHAR")])]
    schema = {t.name: {c.name: c.type for c in t.columns} for t in tables}
    layer = load_section("sample", schema, REPO_LAYER)
    with pytest.raises(PlanValidationError) as exc:
        validate_plan(plan(source_table="products", columns=[{"table": "products", "column": "sku"}],
                           joins=["orders_to_customers"]), tables, layer)
    assert only_issue(exc) == ValidationIssue(
        field="joins.0", code="join_not_connected", item="orders_to_customers",
        problem="the join 'orders_to_customers' connects 'orders' and 'customers', and neither "
                "is the source table or brought in by an earlier join")


def test_every_issue_is_reported_not_only_the_first(sample_layer) -> None:
    with pytest.raises(PlanValidationError) as exc:
        validate_plan(plan(columns=[{"table": "orders", "column": "nope"}, CITY],
                           joins=["made_up"]), SAMPLE_TABLES, sample_layer)
    assert [i.code for i in exc.value.issues] == ["undeclared_join", "unknown_column", "table_not_joined"]


# --- declared joins only (RC-05, H8) ------------------------------------------------------

def test_undeclared_join_fails_and_declared_join_passes(sample_layer) -> None:
    with pytest.raises(PlanValidationError) as exc:
        validate_plan(plan(joins=["orders_customers_on_city"], columns=[AMOUNT, CITY]),
                      SAMPLE_TABLES, sample_layer)
    assert [i.code for i in exc.value.issues] == ["undeclared_join", "table_not_joined"]
    ok = validate_plan(plan(joins=["orders_to_customers"], columns=[AMOUNT, CITY]),
                       SAMPLE_TABLES, sample_layer)
    assert ok.joins["orders_to_customers"].left == "orders.customer_id"


# --- steward definitions win (US-12) ------------------------------------------------------

def test_term_carries_the_stewards_definition(sample_layer) -> None:
    result = validate_plan(plan(source_table="customers", columns=[],
                                aggregations=[{"kind": "term", "name": "active customer",
                                               "alias": "active customers"}]),
                           SAMPLE_TABLES, sample_layer)
    term = result.terms["active customer"]
    assert term == sample_layer.section.terms[0]
    assert (term.count_distinct, term.join) == ("customers.customer_id", "orders_to_customers")
    assert (term.filter.column, term.filter.op, term.filter.value) == ("orders.order_date",
                                                                       "within_last_days", 90)
    # The definition's join comes from the steward, not from the plan.
    assert list(result.joins) == ["orders_to_customers"]


def test_a_plan_cannot_supply_its_own_term_definition(sample_layer) -> None:
    with pytest.raises(PlanValidationError) as exc:
        validate_plan(plan(columns=[], aggregations=[{
            "kind": "term", "name": "active customer", "alias": "a",
            "filter": {"column": ORDER_DATE, "op": "within_last_days", "value": 30}}]),
            SAMPLE_TABLES, sample_layer)
    assert [i.code for i in exc.value.issues] == ["invalid_plan"]


def test_term_whose_join_differs_only_in_case_uses_the_declared_join(tmp_path: Path) -> None:
    """The loader accepts a term's ``join`` in any case; the validator must not crash on it."""
    path = tmp_path / "semantic_layer.yaml"
    path.write_text(REPO_LAYER.read_text(encoding="utf-8").replace(
        "join: orders_to_customers", "join: Orders_To_Customers"), encoding="utf-8")
    layer = load_section("sample", SAMPLE_SCHEMA, path)
    assert layer.section.terms[0].join == "Orders_To_Customers"
    result = validate_plan(plan(source_table="customers", columns=[],
                                aggregations=[{"kind": "term", "name": "active customer",
                                               "alias": "a"}]), SAMPLE_TABLES, layer)
    assert list(result.joins) == ["orders_to_customers"]


def test_term_names_match_exactly(sample_layer) -> None:
    with pytest.raises(PlanValidationError) as exc:
        validate_plan(plan(source_table="customers", columns=[],
                           aggregations=[{"kind": "term", "name": "Active Customer", "alias": "a"}]),
                      SAMPLE_TABLES, sample_layer)
    assert only_issue(exc).code == "unknown_term"


def test_metric_carries_the_stewards_definition(layer_with_metric) -> None:
    result = validate_plan(plan(columns=[], aggregations=[{"kind": "metric",
                                                           "name": "total order amount",
                                                           "alias": "total"}]),
                           SAMPLE_TABLES, layer_with_metric)
    metric = result.metrics["total order amount"]
    assert (metric.aggregation, metric.column) == ("sum", "orders.amount")


# --- no semantic-layer section ------------------------------------------------------------

@pytest.mark.parametrize("bad, code, item", [
    (plan(joins=["orders_to_customers"]), "undeclared_join", "orders_to_customers"),
    (plan(columns=[], aggregations=[{"kind": "term", "name": "active customer", "alias": "a"}]),
     "unknown_term", "active customer"),
    (plan(columns=[], aggregations=[{"kind": "metric", "name": "total order amount", "alias": "t"}]),
     "unknown_metric", "total order amount"),
])
def test_without_a_section_every_term_join_and_metric_is_rejected(no_section, bad, code, item) -> None:
    assert no_section.section == DatasetSection()
    with pytest.raises(PlanValidationError) as exc:
        validate_plan(bad, SAMPLE_TABLES, no_section)
    issue = only_issue(exc)
    assert (issue.code, issue.item) == (code, item)
    assert "this dataset has no section in semantic_layer.yaml" in issue.problem


def test_without_a_section_a_plain_plan_still_passes(no_section) -> None:
    assert isinstance(validate_plan(plan(), SAMPLE_TABLES, no_section), ValidatedPlan)


# --- capability gate (RC-20, US-07) ----------------------------------------------------------

def test_a_newly_found_unsupported_plan_stops_at_validation(monkeypatch, sample_layer) -> None:
    """A new kind of unsupported plan is handled by adding a rule; it then stops here."""
    def no_top_n_over_100(check) -> None:
        if check.plan.limit and check.plan.limit > 100:
            check.add("limit", "unsupported_operation", "top-N above 100 is not supported")

    bad = plan(limit=500)
    assert isinstance(validate_plan(bad, SAMPLE_TABLES, sample_layer), ValidatedPlan)
    monkeypatch.setattr(validator, "CAPABILITY_RULES", CAPABILITY_RULES + [no_top_n_over_100])
    with pytest.raises(PlanValidationError) as exc:
        validate_plan(bad, SAMPLE_TABLES, sample_layer)
    assert only_issue(exc).code == "unsupported_operation"


# --- structured errors for the planner (TMP-19, H4) ----------------------------------------

def test_errors_are_plain_data_without_filter_values(sample_layer) -> None:
    secret = "Jane Doe 4111-1111"
    with pytest.raises(PlanValidationError) as exc:
        validate_plan(plan(filters=[{"kind": "compare", "column": AMOUNT, "op": "=", "value": secret},
                                    {"kind": "in", "column": {"table": "orders", "column": "x"},
                                     "values": [secret]}]),
                      SAMPLE_TABLES, sample_layer)
    payload = exc.value.for_planner()
    assert payload == [
        {"field": "filters.1.column.column", "code": "unknown_column", "item": "x",
         "problem": "the table 'orders' has no column named 'x'"},
        {"field": "filters.0", "code": "unsupported_operation", "item": "amount",
         "problem": "'amount' is DOUBLE, so its filter values must be a number"},
    ]
    assert secret not in json.dumps(payload) and secret not in str(exc.value)


# --- the validated-plan type ----------------------------------------------------------------

def test_only_the_validator_can_make_a_validated_plan(sample_layer) -> None:
    raw = parse_plan(plan())
    with pytest.raises(TypeError):
        ValidatedPlan(plan=raw, joins={}, terms={}, metrics={}, semantic_version="x")
    with pytest.raises(TypeError, match="only a ValidatedPlan"):
        require_validated(raw)
    with pytest.raises(TypeError):
        require_validated(plan())
    good = validate_plan(raw, SAMPLE_TABLES, sample_layer)
    assert require_validated(good) is good


# --- names are plain data (owner decision on #8, option b) --------------------------------

def _load(name: str, csv: bytes) -> tuple[list[TableProfile], ActiveSemanticLayer]:
    loader.load_csv_upload(io.BytesIO(csv), name)
    return loader.active_dataset().tables, loader.active_semantic_layer()


def test_loaded_column_with_spaces_and_brackets_is_accepted() -> None:
    tables, layer = _load("prices.csv", b"Item,Amount (USD)\nmug,4.5\nlamp,12\n")
    table = tables[0].name
    column = {"table": table, "column": "Amount (USD)"}
    result = validate_plan({"ir_version": 1, "source_table": table, "columns": [],
                            "aggregations": [{"kind": "aggregate", "function": "sum",
                                              "column": column, "alias": "Total (USD)"}]},
                           tables, layer)
    assert result.plan.aggregations[0].column.column == "Amount (USD)"
    with pytest.raises(PlanValidationError) as exc:
        validate_plan({"ir_version": 1, "source_table": table,
                       "columns": [{"table": table, "column": "amount (usd)"}]}, tables, layer)
    assert only_issue(exc).code == "unknown_column"


SQL_LOOKING = 'a"; DROP TABLE x --'


def test_sql_looking_name_is_plain_data_and_nothing_runs(monkeypatch) -> None:
    csv = ('id,"' + SQL_LOOKING.replace('"', '""') + '"\n1,2\n').encode()
    tables, layer = _load("odd.csv", csv)
    table = tables[0].name
    assert SQL_LOOKING in [c.name for c in tables[0].columns]

    calls: list[object] = []
    monkeypatch.setattr(duckdb, "connect", lambda *a, **k: calls.append(a) or pytest.fail("ran"))
    monkeypatch.setattr(executor, "connect_read_only", lambda *a, **k: calls.append(a))

    # The exact loaded name is accepted, as a name and nothing else.
    ok = validate_plan({"ir_version": 1, "source_table": table,
                        "columns": [{"table": table, "column": SQL_LOOKING}]}, tables, layer)
    assert ok.plan.columns[0].column == SQL_LOOKING
    # A SQL-looking name that is not in the schema is refused, named in the error.
    with pytest.raises(PlanValidationError) as exc:
        validate_plan({"ir_version": 1, "source_table": table,
                       "columns": [{"table": table, "column": 'id"; DROP TABLE x --'}]}, tables, layer)
    assert only_issue(exc).item == 'id"; DROP TABLE x --'
    with pytest.raises(PlanValidationError):
        validate_plan({"ir_version": 1, "source_table": f'{table}"; DROP TABLE x --',
                       "columns": [{"table": table, "column": "id"}]}, tables, layer)
    assert calls == []
    # The stored dataset is unchanged.
    assert [c.name for c in loader.active_dataset().tables[0].columns] == ["id", SQL_LOOKING]


# --- executes nothing, calls no model ----------------------------------------------------------

def test_validator_executes_nothing(monkeypatch, sample_layer) -> None:
    executions: list[object] = []
    monkeypatch.setattr(duckdb, "connect", lambda *a, **k: executions.append(a))
    monkeypatch.setattr(executor, "connect_read_only", lambda *a, **k: executions.append(a))
    validate_plan(plan(joins=["orders_to_customers"], columns=[CITY]), SAMPLE_TABLES, sample_layer)
    with pytest.raises(PlanValidationError):
        validate_plan(plan(source_table="nope"), SAMPLE_TABLES, sample_layer)
    assert executions == []


def test_validator_imports_no_database_executor_or_model() -> None:
    tree = ast.parse(Path(validator.__file__).read_text(encoding="utf-8"))
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imported |= {a.name for node in ast.walk(tree) if isinstance(node, ast.Import) for a in node.names}
    forbidden = {"duckdb", "sqlite3", "app.pipeline.executor", "app.llm", "app.pipeline.loader"}
    assert not {m for m in imported if m and any(m == f or m.startswith(f + ".") for f in forbidden)}
