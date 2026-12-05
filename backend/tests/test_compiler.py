"""Issue #9 (TMP-11): the SQL compiler (RC-01, RC-02, RC-05, RC-06; H2, H3, H8)."""

from __future__ import annotations

import ast
import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest
import sqlglot
from sqlglot import exp

from app.pipeline import compiler, executor, loader, validator
from app.pipeline.compiler import (
    CompileError,
    UnsafeSQLError,
    check_read_only_select,
    compile_plan,
    resolve_last,
)
from app.pipeline.ir import parse_plan, plan_to_json
from app.pipeline.validator import ValidatedPlan, validate_plan
from app.semantic.loader import ActiveSemanticLayer, load_section
from app.semantic.schema import Join

from test_validator import REPO_LAYER, SAMPLE_SCHEMA, SAMPLE_TABLES

BACKEND = Path(__file__).resolve().parents[1]
TODAY = dt.date(2026, 3, 31)  # a fixed clock

AMOUNT = {"table": "orders", "column": "amount"}
ORDER_DATE = {"table": "orders", "column": "order_date"}
CATEGORY = {"table": "orders", "column": "category"}
STATUS = {"table": "orders", "column": "status"}
CITY = {"table": "customers", "column": "city"}


@pytest.fixture
def layer(tmp_path: Path) -> ActiveSemanticLayer:
    """The repository's sample section plus one metric."""
    path = tmp_path / "semantic_layer.yaml"
    path.write_text(REPO_LAYER.read_text(encoding="utf-8") + """
    metrics:
      - name: total order amount
        description: The sum of the amount of every order.
        aggregation: sum
        column: orders.amount
""", encoding="utf-8")
    return load_section("sample", SAMPLE_SCHEMA, path)


def plan(**parts) -> dict:
    base = {"ir_version": 1, "source_table": "orders", "columns": [AMOUNT]}
    base.update(parts)
    return base


def compile_dict(data: dict, layer: ActiveSemanticLayer, today: dt.date = TODAY):
    return compile_plan(validate_plan(data, SAMPLE_TABLES, layer), layer, today=today)


def forged(data: dict, layer: ActiveSemanticLayer, **fields) -> ValidatedPlan:
    """A ValidatedPlan that skipped the validator, to test the compiler's own checks."""
    values = {"plan": parse_plan(data), "joins": {}, "terms": {}, "metrics": {},
              "semantic_version": layer.version}
    values.update(fields)
    return ValidatedPlan(**values, _token=validator._CONSTRUCT)


# --- input: only a validated plan --------------------------------------------------------

def test_compiler_accepts_only_a_validated_plan(layer) -> None:
    raw = parse_plan(plan())
    for not_validated in (raw, plan(), plan_to_json(raw), None):
        with pytest.raises(TypeError, match="only a ValidatedPlan"):
            compile_plan(not_validated, layer, today=TODAY)
    assert compile_dict(plan(), layer).sql == 'SELECT "orders"."amount" FROM "orders"'


def test_an_invalid_plan_never_reaches_sql(monkeypatch, layer) -> None:
    built: list[object] = []
    monkeypatch.setattr(compiler._Builder, "build", lambda self: built.append(self))
    with pytest.raises(validator.PlanValidationError):
        compile_dict(plan(source_table="nope"), layer)
    assert built == []


def test_today_must_be_a_date(layer) -> None:
    validated = validate_plan(plan(), SAMPLE_TABLES, layer)
    with pytest.raises(CompileError):
        compile_plan(validated, layer, today=dt.datetime(2026, 3, 31, 12))


# --- golden SQL, one per IR operation ----------------------------------------------------

DATE_RANGE = ('"orders"."order_date" >= CAST(\'{start}\' AS DATE) '
              'AND "orders"."order_date" < CAST(\'2026-04-01\' AS DATE)')

GOLDEN = {
    "columns": (
        plan(columns=[AMOUNT, CATEGORY]),
        'SELECT "orders"."amount", "orders"."category" FROM "orders"'),
    "compare filter": (
        plan(filters=[{"kind": "compare", "column": AMOUNT, "op": ">=", "value": 10.5}]),
        'SELECT "orders"."amount" FROM "orders" WHERE "orders"."amount" >= 10.5'),
    "in filter": (
        plan(filters=[{"kind": "in", "column": STATUS, "values": ["paid", "open"]}]),
        'SELECT "orders"."amount" FROM "orders" WHERE "orders"."status" IN (\'paid\', \'open\')'),
    "between filter": (
        plan(filters=[{"kind": "between", "column": ORDER_DATE,
                       "low": "2026-01-01", "high": "2026-01-31"}]),
        'SELECT "orders"."amount" FROM "orders" WHERE "orders"."order_date" '
        "BETWEEN '2026-01-01' AND '2026-01-31'"),
    "relative date filter": (
        plan(filters=[{"kind": "relative_date", "column": ORDER_DATE, "last": 90, "unit": "day"}]),
        'SELECT "orders"."amount" FROM "orders" WHERE ' + DATE_RANGE.format(start="2025-12-31")),
    "several filters": (
        plan(filters=[{"kind": "compare", "column": STATUS, "op": "!=", "value": "void"},
                      {"kind": "compare", "column": AMOUNT, "op": "<", "value": 3}]),
        'SELECT "orders"."amount" FROM "orders" WHERE "orders"."status" <> \'void\' '
        'AND "orders"."amount" < 3'),
    "aggregations": (
        plan(columns=[], aggregations=[
            {"kind": "aggregate", "function": "sum", "column": AMOUNT, "alias": "total"},
            {"kind": "aggregate", "function": "avg", "column": AMOUNT, "alias": "mean"},
            {"kind": "aggregate", "function": "min", "column": AMOUNT, "alias": "low"},
            {"kind": "aggregate", "function": "max", "column": AMOUNT, "alias": "high"},
            {"kind": "aggregate", "function": "count", "alias": "orders"},
            {"kind": "aggregate", "function": "count", "column": AMOUNT, "alias": "with amount"},
            {"kind": "aggregate", "function": "count_distinct", "column": CATEGORY, "alias": "kinds"},
        ]),
        'SELECT SUM("orders"."amount") AS "total", AVG("orders"."amount") AS "mean", '
        'MIN("orders"."amount") AS "low", MAX("orders"."amount") AS "high", '
        'COUNT(*) AS "orders", COUNT("orders"."amount") AS "with amount", '
        'COUNT(DISTINCT "orders"."category") AS "kinds" FROM "orders"'),
    "metric": (
        plan(columns=[], aggregations=[{"kind": "metric", "name": "total order amount", "alias": "total"}]),
        'SELECT SUM("orders"."amount") AS "total" FROM "orders"'),
    "term": (
        {"ir_version": 1, "source_table": "customers",
         "aggregations": [{"kind": "term", "name": "active customer", "alias": "active"}]},
        'SELECT COUNT(DISTINCT "customers"."customer_id") FILTER(WHERE '
        + DATE_RANGE.format(start="2025-12-31") + ') AS "active" FROM "customers" '
        'INNER JOIN "orders" ON "orders"."customer_id" = "customers"."customer_id"'),
    "group by": (
        plan(columns=[CATEGORY], group_by=[CATEGORY],
             aggregations=[{"kind": "aggregate", "function": "sum", "column": AMOUNT, "alias": "total"}]),
        'SELECT "orders"."category", SUM("orders"."amount") AS "total" FROM "orders" '
        'GROUP BY "orders"."category"'),
    "group by column not selected is output": (
        plan(columns=[], group_by=[CATEGORY],
             aggregations=[{"kind": "aggregate", "function": "count", "alias": "n"}]),
        'SELECT "orders"."category", COUNT(*) AS "n" FROM "orders" GROUP BY "orders"."category"'),
    "time bucket": (
        plan(columns=[], time_bucket={"column": ORDER_DATE, "unit": "month", "alias": "month"},
             aggregations=[{"kind": "aggregate", "function": "count", "alias": "n"}]),
        'SELECT DATE_TRUNC(\'MONTH\', "orders"."order_date") AS "month", COUNT(*) AS "n" '
        'FROM "orders" GROUP BY DATE_TRUNC(\'MONTH\', "orders"."order_date")'),
    "order by column and alias": (
        plan(columns=[CATEGORY], group_by=[CATEGORY],
             aggregations=[{"kind": "aggregate", "function": "sum", "column": AMOUNT, "alias": "total"}],
             order_by=[{"alias": "total", "direction": "desc"}, {"column": CATEGORY}]),
        'SELECT "orders"."category", SUM("orders"."amount") AS "total" FROM "orders" '
        'GROUP BY "orders"."category" ORDER BY "total" DESC, "orders"."category" ASC'),
    "top n": (
        plan(order_by=[{"column": AMOUNT, "direction": "desc"}], limit=5),
        'SELECT "orders"."amount" FROM "orders" ORDER BY "orders"."amount" DESC LIMIT 5'),
    "declared join": (
        plan(joins=["orders_to_customers"], columns=[CITY, AMOUNT]),
        'SELECT "customers"."city", "orders"."amount" FROM "orders" '
        'INNER JOIN "customers" ON "orders"."customer_id" = "customers"."customer_id"'),
}


@pytest.mark.parametrize("name", list(GOLDEN))
def test_golden_sql_per_operation(name: str, layer) -> None:
    data, expected = GOLDEN[name]
    compiled = compile_dict(data, layer)
    assert compiled.sql == expected
    check_read_only_select(compiled.sql)


def test_golden_sql_runs_on_the_sample_dataset(layer) -> None:
    # The compiled SQL is valid DuckDB. The test runs it; the compiler itself runs nothing.
    loader.load_sample()
    tables = loader.active_dataset().tables
    sample = loader.active_semantic_layer()
    connection = executor.connect_read_only()
    try:
        for name, (data, _) in GOLDEN.items():
            if name == "metric":
                continue  # the repository's sample section declares no metric
            compiled = compile_plan(validate_plan(data, tables, sample), sample, today=TODAY)
            connection.execute(compiled.sql).fetchall()
    finally:
        connection.close()


# --- terms: declared join + filter + distinct count, no subquery -------------------------

def test_term_is_a_declared_join_plus_filter_with_a_distinct_count(layer) -> None:
    compiled = compile_dict(GOLDEN["term"][0], layer)
    tree = sqlglot.parse_one(compiled.sql, read="duckdb")
    assert not list(tree.find_all(exp.Subquery)) and tree.find(exp.With) is None
    assert len(list(tree.find_all(exp.Select))) == 1
    [join] = tree.args["joins"]
    assert join.this.name == "orders"
    assert tree.find(exp.Filter).this.find(exp.Distinct) is not None
    assert [r.source for r in compiled.resolved_dates] == ["term 'active customer'"]


CUSTOMER_ID = {"table": "customers", "column": "customer_id"}


@pytest.mark.parametrize("other", [
    {"kind": "aggregate", "function": "count", "alias": "customers"},
    {"kind": "aggregate", "function": "count_distinct", "column": CUSTOMER_ID, "alias": "customers"},
    {"kind": "metric", "name": "total order amount", "alias": "total"},
])
def test_term_whose_join_would_change_other_measures_is_refused(other, layer) -> None:
    # The term's join applies to the whole query: COUNT(*) over customers would count
    # orders (fan-out) and customers without orders would drop out. Refused, not wrong.
    data = {"ir_version": 1, "source_table": "customers",
            "aggregations": [{"kind": "term", "name": "active customer", "alias": "active"}, other]}
    if other["kind"] == "metric":
        data["source_table"] = "orders"
    with pytest.raises(CompileError, match="would change the other measures"):
        compile_dict(data, layer)


def test_term_with_the_join_in_the_plan_or_only_terms_compiles(layer) -> None:
    only_terms = {"ir_version": 1, "source_table": "customers", "group_by": [CITY],
                  "aggregations": [{"kind": "term", "name": "active customer", "alias": "active"}]}
    tree = sqlglot.parse_one(compile_dict(only_terms, layer).sql, read="duckdb")
    assert tree.args.get("where") is None  # the term's filter is on its own aggregate
    joined = dict(only_terms, joins=["orders_to_customers"], group_by=[],
                  aggregations=only_terms["aggregations"]
                  + [{"kind": "aggregate", "function": "count", "alias": "order rows"}])
    assert "INNER JOIN" in compile_dict(joined, layer).sql


def test_refused_mixed_plan_would_have_given_a_wrong_number() -> None:
    # Why the refusal matters, on the real sample: the join changes the customer count.
    loader.load_sample()
    connection = executor.connect_read_only()
    try:
        alone = connection.execute('SELECT COUNT(*) FROM "customers"').fetchone()[0]
        joined = connection.execute('SELECT COUNT(*) FROM "customers" INNER JOIN "orders" '
                                    'ON "orders"."customer_id" = "customers"."customer_id"').fetchone()[0]
    finally:
        connection.close()
    assert alone != joined


# --- relative dates ----------------------------------------------------------------------

@pytest.mark.parametrize(("today", "last", "unit", "start"), [
    (dt.date(2026, 3, 31), 90, "day", dt.date(2025, 12, 31)),
    (dt.date(2026, 3, 31), 2, "week", dt.date(2026, 3, 17)),
    (dt.date(2026, 3, 31), 1, "month", dt.date(2026, 2, 28)),
    (dt.date(2026, 3, 31), 1, "quarter", dt.date(2025, 12, 31)),
    (dt.date(2028, 2, 29), 1, "year", dt.date(2027, 2, 28)),
    (dt.date(2026, 1, 15), 13, "month", dt.date(2024, 12, 15)),
])
def test_relative_dates_resolve_to_an_inclusive_range_ending_today(today, last, unit, start) -> None:
    assert resolve_last(today, last, unit) == (start, today)


def test_resolved_dates_are_recorded_and_replace_any_draft_value(layer) -> None:
    data = plan(filters=[{"kind": "compare", "column": STATUS, "op": "=", "value": "paid"},
                         {"kind": "relative_date", "column": ORDER_DATE, "last": 3, "unit": "month",
                          "resolved": {"start": "2000-01-01", "end": "2000-12-31"}}])
    compiled = compile_dict(data, layer)
    assert compiled.today == TODAY
    [record] = compiled.resolved_dates
    assert (record.source, record.last, record.unit) == ("filters.1", 3, "month")
    assert (record.start, record.end) == (dt.date(2025, 12, 31), TODAY)
    resolved = compiled.plan.filters[1].resolved
    assert (resolved.start, resolved.end) == (record.start, record.end)
    assert "2000-" not in compiled.sql and "2025-12-31" in compiled.sql
    assert compiled.plan.filters[0] == validate_plan(data, SAMPLE_TABLES, layer).plan.filters[0]


# --- determinism (RC-06) -----------------------------------------------------------------

DETERMINISM_PLAN = plan(
    joins=["orders_to_customers"], columns=[CITY], group_by=[CITY, CATEGORY],
    time_bucket={"column": ORDER_DATE, "unit": "week", "alias": "week"},
    aggregations=[{"kind": "aggregate", "function": "sum", "column": AMOUNT, "alias": "total"},
                  {"kind": "term", "name": "active customer", "alias": "active"},
                  {"kind": "metric", "name": "total order amount", "alias": "metric total"}],
    filters=[{"kind": "in", "column": STATUS, "values": ["paid", "open", "late"]},
             {"kind": "relative_date", "column": ORDER_DATE, "last": 6, "unit": "month"}],
    order_by=[{"alias": "total", "direction": "desc"}], limit=50,
)

_CHILD = """
import datetime as dt, json, sys
from pathlib import Path
from app.pipeline.compiler import compile_plan
from app.pipeline.validator import validate_plan
from app.semantic.loader import load_section
from test_validator import SAMPLE_SCHEMA, SAMPLE_TABLES
data, layer_path = json.loads(sys.argv[1]), Path(sys.argv[2])
layer = load_section("sample", SAMPLE_SCHEMA, layer_path)
compiled = compile_plan(validate_plan(data, SAMPLE_TABLES, layer), layer, today=dt.date(2026, 3, 31))
sys.stdout.buffer.write(compiled.sql.encode("utf-8"))
"""


def test_same_plan_gives_byte_identical_sql_in_this_and_another_process(layer, tmp_path) -> None:
    first = compile_dict(DETERMINISM_PLAN, layer).sql
    assert compile_dict(json.loads(json.dumps(DETERMINISM_PLAN)), layer).sql == first
    layer_path = tmp_path / "semantic_layer.yaml"
    env_path = str(BACKEND) + (";" if sys.platform == "win32" else ":") + str(BACKEND / "tests")
    for seed in ("0", "1"):  # different hash seeds: no dependence on set or dict ordering
        result = subprocess.run(
            [sys.executable, "-c", _CHILD, json.dumps(DETERMINISM_PLAN), str(layer_path)],
            capture_output=True, check=True, cwd=BACKEND,
            env={**os.environ, "PYTHONPATH": env_path, "PYTHONHASHSEED": seed},
        )
        assert result.stdout == first.encode("utf-8")


def test_a_different_today_changes_only_the_dates(layer) -> None:
    a = compile_dict(DETERMINISM_PLAN, layer, today=TODAY).sql
    b = compile_dict(DETERMINISM_PLAN, layer, today=dt.date(2026, 4, 30)).sql
    dates = re.compile(r"'\d{4}-\d{2}-\d{2}'")
    assert a != b and dates.sub("D", a) == dates.sub("D", b)


# --- the parse-back check (required H3 test) ---------------------------------------------

@pytest.mark.parametrize("sql", [
    "INSERT INTO orders VALUES (1)",
    "UPDATE orders SET amount = 0",
    "DELETE FROM orders",
    "CREATE TABLE x AS SELECT 1",
    "CREATE TEMP TABLE x AS SELECT 1",
    "DROP TABLE orders",
    "ALTER TABLE orders ADD COLUMN y INT",
    "TRUNCATE orders",
    "COPY orders TO 'out.csv'",
    "ATTACH 'other.db'",
    "PRAGMA enable_profiling",
    "SET threads = 1",
    "SELECT * INTO x FROM orders",
    "SELECT 1; SELECT 2",
    "SELECT 1; DROP TABLE orders",
    "SELECT * FROM orders; --",
    "",
    "   ",
    "SELECT FROM WHERE (",
])
def test_anything_but_one_read_only_select_is_rejected(sql: str) -> None:
    with pytest.raises(UnsafeSQLError):
        check_read_only_select(sql)


def test_compiled_sql_that_is_not_a_single_select_is_rejected_before_it_leaves(monkeypatch, layer) -> None:
    monkeypatch.setattr(compiler._Builder, "build",
                        lambda self: exp.Drop(this=exp.to_table("orders"), kind="TABLE"))
    with pytest.raises(UnsafeSQLError):
        compile_dict(plan(), layer)


# --- identifiers and values (owner decision on #8; required tests) -----------------------

def test_identifiers_are_built_by_sqlglot_and_always_quoted(layer) -> None:
    source = Path(compiler.__file__).read_text(encoding="utf-8")
    assert "quoted=True" in source
    tree = sqlglot.parse_one(compile_dict(DETERMINISM_PLAN, layer).sql, read="duckdb")
    identifiers = list(tree.find_all(exp.Identifier))
    assert identifiers and all(i.quoted for i in identifiers)


def test_filter_value_that_looks_like_sql_stays_inert_data(layer) -> None:
    evil = "'; DROP TABLE x; --"
    data = plan(filters=[{"kind": "compare", "column": STATUS, "op": "=", "value": evil}])
    sql = compile_dict(data, layer).sql
    assert sql.endswith("WHERE \"orders\".\"status\" = '''; DROP TABLE x; --'")
    tree = sqlglot.parse_one(sql, read="duckdb")
    assert tree.find(exp.EQ).expression.this == evil  # one string literal
    # Even on a writable connection the value is only compared, never run.
    connection = duckdb.connect()
    try:
        connection.execute("CREATE TABLE orders (amount DOUBLE, status VARCHAR); CREATE TABLE x (i INT)")
        connection.execute("INSERT INTO orders VALUES (1, 'paid'), (2, ?)", [evil])
        assert connection.execute(sql).fetchall() == [(2.0,)]
        assert connection.execute("SELECT count(*) FROM x").fetchall() == [(0,)]
    finally:
        connection.close()


def _load(name: str, csv: bytes):
    loader.load_csv_upload(io.BytesIO(csv), name)
    return loader.active_dataset().tables, loader.active_semantic_layer()


def test_loaded_column_amount_usd_compiles_and_runs() -> None:
    tables, layer = _load("prices.csv", b"Item,Amount (USD)\nmug,4.5\nlamp,12\n")
    table = tables[0].name
    column = {"table": table, "column": "Amount (USD)"}
    data = {"ir_version": 1, "source_table": table,
            "aggregations": [{"kind": "aggregate", "function": "sum", "column": column,
                              "alias": "Total (USD)"}],
            "filters": [{"kind": "compare", "column": column, "op": ">", "value": 1}]}
    compiled = compile_plan(validate_plan(data, tables, layer), layer, today=TODAY)
    assert '"Amount (USD)"' in compiled.sql and 'AS "Total (USD)"' in compiled.sql
    connection = executor.connect_read_only()
    try:
        cursor = connection.execute(compiled.sql)
        assert cursor.fetchall() == [(16.5,)]
        assert [d[0] for d in cursor.description] == ["Total (USD)"]
    finally:
        connection.close()


SQL_LOOKING = 'a"; DROP TABLE x --'


def test_sql_looking_name_is_safely_quoted_and_never_executed() -> None:
    csv = ('id,"' + SQL_LOOKING.replace('"', '""') + '"\n1,2\n3,4\n').encode()
    tables, layer = _load("odd.csv", csv)
    table = tables[0].name
    ref = {"table": table, "column": SQL_LOOKING}
    data = {"ir_version": 1, "source_table": table, "columns": [ref],
            "order_by": [{"column": ref, "direction": "desc"}]}
    sql = compile_plan(validate_plan(data, tables, layer), layer, today=TODAY).sql
    assert '"a""; DROP TABLE x --"' in sql
    check_read_only_select(sql)
    tree = sqlglot.parse_one(sql, read="duckdb")
    assert not list(tree.find_all(exp.Drop))
    assert {c.name for c in tree.find_all(exp.Column)} == {SQL_LOOKING}

    connection = executor.connect_read_only()
    try:
        assert connection.execute(sql).fetchall() == [(4,), (2,)]
    finally:
        connection.close()

    # Even on a writable copy that has a table x, the name is only a column name.
    writable = duckdb.connect()
    try:
        writable.execute(f'CREATE TABLE "{table}" (id INT, "a""; DROP TABLE x --" INT)')
        writable.execute(f'INSERT INTO "{table}" VALUES (1, 2), (3, 4)')
        writable.execute("CREATE TABLE x (i INT)")
        assert writable.execute(sql).fetchall() == [(4,), (2,)]
        assert writable.execute("SELECT count(*) FROM x").fetchall() == [(0,)]
    finally:
        writable.close()


def test_non_finite_numbers_are_refused(layer) -> None:
    data = plan(filters=[{"kind": "compare", "column": AMOUNT, "op": ">", "value": float("inf")}])
    validated = forged(data, layer)
    with pytest.raises(CompileError, match="finite"):
        compile_plan(validated, layer, today=TODAY)


# --- the compiler checks joins itself (defence in depth, RC-05) --------------------------

def test_undeclared_join_is_refused_even_if_the_validator_was_bypassed(layer) -> None:
    rogue = Join(name="orders_to_cities", description="Not declared.",
                 left="orders.category", right="customers.city")
    data = plan(joins=["orders_to_cities"], columns=[CITY])
    with pytest.raises(CompileError, match="not declared"):
        compile_plan(forged(data, layer, joins={"orders_to_cities": rogue}), layer, today=TODAY)


def test_declared_join_name_with_a_different_definition_is_refused(layer) -> None:
    altered = Join(name="orders_to_customers", description="Each order belongs to the customer.",
                   left="orders.category", right="customers.city")
    data = plan(joins=["orders_to_customers"], columns=[CITY])
    with pytest.raises(CompileError, match="not declared"):
        compile_plan(forged(data, layer, joins={"orders_to_customers": altered}), layer, today=TODAY)


def test_join_missing_from_the_validated_plan_is_refused(layer) -> None:
    data = plan(joins=["orders_to_customers"], columns=[CITY])
    with pytest.raises(CompileError, match="not part of the validated plan"):
        compile_plan(forged(data, layer), layer, today=TODAY)


def test_join_is_refused_when_the_active_section_does_not_declare_it(layer) -> None:
    validated = validate_plan(plan(joins=["orders_to_customers"], columns=[CITY]), SAMPLE_TABLES, layer)
    empty = load_section("other.csv", SAMPLE_SCHEMA, REPO_LAYER)
    stale = ActiveSemanticLayer(dataset_key="sample", version=layer.version, section=empty.section)
    with pytest.raises(CompileError, match="not declared"):
        compile_plan(validated, stale, today=TODAY)


def test_undeclared_term_is_refused(layer) -> None:
    data = {"ir_version": 1, "source_table": "customers",
            "aggregations": [{"kind": "term", "name": "loyal customer", "alias": "loyal"}]}
    with pytest.raises(CompileError, match="not declared"):
        compile_plan(forged(data, layer), layer, today=TODAY)


def test_a_different_semantic_layer_version_is_refused(layer) -> None:
    validated = validate_plan(plan(), SAMPLE_TABLES, layer)
    other = load_section("sample", SAMPLE_SCHEMA, REPO_LAYER)
    with pytest.raises(CompileError, match="different version"):
        compile_plan(validated, other, today=TODAY)


# --- the compiler runs nothing and calls no model ----------------------------------------

def test_compiler_executes_nothing(monkeypatch, layer) -> None:
    calls: list[object] = []
    monkeypatch.setattr(duckdb, "connect", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(executor, "connect_read_only", lambda *a, **k: calls.append(a))
    compile_dict(DETERMINISM_PLAN, layer)
    assert calls == []


def test_compiler_imports_no_database_executor_or_model() -> None:
    tree = ast.parse(Path(compiler.__file__).read_text(encoding="utf-8"))
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imported |= {a.name for node in ast.walk(tree) if isinstance(node, ast.Import) for a in node.names}
    forbidden = {"duckdb", "sqlite3", "app.pipeline.executor", "app.llm", "app.pipeline.loader",
                 "app.pipeline.planner"}
    assert not {m for m in imported if m and any(m == f or m.startswith(f + ".") for f in forbidden)}
