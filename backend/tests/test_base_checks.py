"""Issue #28 (TMP-18): base result sanity checks (RC-03, RISK-02; H4, H5, H6, H10).

Thresholds are the owner's OD-5 decision on #28 ("all recommendations"). Each check is tested
with result fixtures on both sides of its threshold, and every message is checked for row
values. Every pipeline test uses the mock provider (AR-11).
"""

from __future__ import annotations

import datetime as dt
import io
import re
from pathlib import Path

import pytest

from app.audit.events import AuditStore
from app.llm.mock import MockProvider
from app.pipeline import loader, question
from app.pipeline.checks import base
from app.pipeline.checks.base import (
    BaseChecksConfig,
    ChecksConfigError,
    empty_result,
    helper_sql,
    impossible_percentage,
    load_config,
    row_multiplication,
    run_base_checks,
)
from app.pipeline.compiler import compile_plan
from app.pipeline.executor import QueryDatabaseError, QueryResult
from app.pipeline.question import REASONS, run_question
from app.pipeline.validator import validate_plan

TODAY = dt.date(2026, 12, 10)
CLEAR = {"ambiguous": False, "alternatives": []}
CONFIG = load_config()

PERCENT_CSV = (b"region,discount_pct,Share %,margin rate,amount\n"
               b"Westbrook,12.5,40,150,10.25\n"
               b"Eastport,30,60,20,99.5\n")


def agg(function: str, table: str, column: str | None, alias: str = "value") -> dict:
    measure = {"kind": "aggregate", "function": function, "alias": alias}
    if column is not None:
        measure["column"] = {"table": table, "column": column}
    return measure


def prepare(plan: dict):
    tables, layer = loader.active_dataset().tables, loader.active_semantic_layer()
    validated = validate_plan(plan, tables, layer)
    return validated, compile_plan(validated, layer, today=TODAY)


def result(columns: list[str], rows: list[tuple]) -> QueryResult:
    return QueryResult(columns=tuple(columns), rows=rows, row_count=len(rows), truncated=False,
                       elapsed_ms=1, purpose="answer")


def config(**changes) -> BaseChecksConfig:
    data = CONFIG.model_dump()
    for path, value in changes.items():
        check, key = path.split("__")
        data["checks"][check][key] = value
    return BaseChecksConfig.model_validate(data)


@pytest.fixture
def sample() -> None:
    loader.load_sample()


@pytest.fixture
def percent_upload() -> None:
    loader.load_csv_upload(io.BytesIO(PERCENT_CSV), "discounts.csv")


# --- configuration (OD-5) --------------------------------------------------------------------

def test_starting_checks_and_thresholds_come_from_configuration() -> None:
    assert Path(base.CONFIG_PATH).name == "base_checks.yaml"
    assert CONFIG.version == "base-checks-v1"
    rule = CONFIG.checks.impossible_percentage
    assert (rule.name_symbols, rule.name_words, rule.min, rule.max) == (
        ["%"], ["percent", "percentage", "pct"], 0, 100)
    assert CONFIG.checks.row_multiplication.max_ratio == 1.0
    assert CONFIG.checks.empty_result.enabled


def test_the_committed_configuration_loads() -> None:
    # The file shipped in the repo is valid, so the backend starts (owner decision on #28, C).
    base._load.cache_clear()
    loaded = load_config()
    assert loaded == CONFIG and loaded.version == "base-checks-v1"
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:  # runs startup
        assert client.get("/health").json() == {"status": "ok"}


@pytest.mark.parametrize(("content", "problem"), [
    ("version: x\nchecks:\n  empty_result: {enabled: true}\n", "checks.impossible_percentage: Field required"),
    ("version: [unclosed\n", "while parsing"),
    (None, "No such file or directory"),
])
def test_an_unusable_configuration_stops_startup(tmp_path, monkeypatch, content, problem) -> None:
    from fastapi.testclient import TestClient

    from app.main import app

    bad = tmp_path / "base_checks.yaml"
    if content is not None:
        bad.write_text(content, encoding="utf-8")
    monkeypatch.setattr(base, "CONFIG_PATH", bad)
    with pytest.raises(ChecksConfigError) as error:
        with TestClient(app):
            pass  # startup must fail before anything is served
    message = str(error.value)
    assert str(bad) in message and problem in message and "will not start" in message


def test_malformed_configuration_is_refused(tmp_path) -> None:
    bad = tmp_path / "checks.yaml"
    bad.write_text("version: x\nchecks:\n  empty_result: {enabled: true}\n", encoding="utf-8")
    with pytest.raises(ChecksConfigError):
        load_config(bad)
    with pytest.raises(ValueError):
        config(impossible_percentage__min=200)
    with pytest.raises(ValueError):
        config(row_multiplication__max_ratio=0.5)


def test_a_disabled_check_does_not_run(sample) -> None:
    validated, compiled = prepare({"ir_version": 1, "source_table": "orders",
                                   "aggregations": [agg("sum", "orders", "amount")]})
    outcomes = run_base_checks(validated, compiled, result(["value"], [(5.0,)]),
                               config(empty_result__enabled=False))
    assert [o.check for o in outcomes] == ["impossible_percentage", "row_multiplication"]


def test_each_check_records_exactly_one_outcome(sample) -> None:
    validated, compiled = prepare({"ir_version": 1, "source_table": "orders",
                                   "aggregations": [agg("sum", "orders", "amount")]})
    outcomes = run_base_checks(validated, compiled, result(["value"], [(5.0,)]))
    assert [o.check for o in outcomes] == ["empty_result", "impossible_percentage", "row_multiplication"]
    assert all(o.outcome in base.OUTCOMES and o.config_version == CONFIG.version for o in outcomes)


# --- empty_result: a non-blocking warning (POLICY P-8) ----------------------------------------

def test_zero_rows_is_a_warning_not_a_failure(sample) -> None:
    validated, compiled = prepare({"ir_version": 1, "source_table": "orders",
                                   "columns": [{"table": "orders", "column": "status"}]})
    outcome = empty_result(validated, compiled, result(["status"], []), CONFIG)
    assert outcome.outcome == "warning" and not outcome.blocks_release
    one = empty_result(validated, compiled, result(["status"], [("completed",)]), CONFIG)
    assert one.outcome == "passed"


@pytest.mark.parametrize(("function", "value", "expected"), [
    ("count", 0, "warning"), ("count", 1, "passed"),
    ("count_distinct", 0, "warning"),
    ("sum", None, "warning"), ("sum", 0, "passed"), ("sum", 0.01, "passed"),
    ("avg", None, "warning"),
])
def test_ungrouped_aggregate_with_nothing_counted_is_empty(sample, function, value, expected) -> None:
    validated, compiled = prepare({"ir_version": 1, "source_table": "orders",
                                   "aggregations": [agg(function, "orders", "amount")]})
    assert empty_result(validated, compiled, result(["value"], [(value,)]), CONFIG).outcome == expected


def test_a_grouped_zero_count_is_not_empty(sample) -> None:
    validated, compiled = prepare({"ir_version": 1, "source_table": "orders",
                                   "aggregations": [agg("count", "orders", "amount")],
                                   "group_by": [{"table": "orders", "column": "status"}]})
    assert empty_result(validated, compiled, result(["status", "value"], [("completed", 0)]), CONFIG).outcome == "passed"


def test_empty_result_is_released_with_a_warning_and_no_retry(sample) -> None:
    empty_plan = {"ir_version": 1, "source_table": "orders",
                  "aggregations": [agg("sum", "orders", "amount", "total")],
                  "filters": [{"kind": "compare", "column": {"table": "orders", "column": "status"},
                               "op": "=", "value": "no such status"}]}
    mock = MockProvider([CLEAR, empty_plan])
    outcome = run_question("q-empty", "Total for no status?", mock, today=TODAY)
    assert outcome.failure is None and outcome.answer.status == "empty" and outcome.answer.rows == []
    assert len(mock.calls) == 2  # the ambiguity check and one plan: no retry (H6, P-8)
    events = [s.event for s in AuditStore().read("q-empty") if s.event.event_type == "check_result"]
    empty = next(e for e in events if e.check == "empty_result")
    assert (empty.outcome, empty.passed, empty.config_version) == ("warning", True, CONFIG.version)


# --- impossible_percentage --------------------------------------------------------------------

@pytest.mark.parametrize(("column", "is_percentage"), [
    ("discount_pct", True), ("Share %", True), ("Percent Done", True), ("percentage", True),
    ("margin rate", False), ("amount", False), ("pctl", False), ("percentile", False),
])
def test_percentage_columns_are_found_by_name(column, is_percentage) -> None:
    assert base.is_percentage_column(column, CONFIG) is is_percentage


@pytest.mark.parametrize(("value", "expected"), [
    (0, "passed"), (100, "passed"), (55.5, "passed"), (0.25, "passed"),
    (100.01, "failed"), (-0.5, "failed"), (150, "failed"),
])
def test_percentage_range_both_sides(percent_upload, value, expected) -> None:
    validated, compiled = prepare({"ir_version": 1, "source_table": "discounts",
                                   "aggregations": [agg("avg", "discounts", "discount_pct")]})
    outcome = impossible_percentage(validated, compiled, result(["value"], [(value,)]), CONFIG)
    assert outcome.outcome == expected
    assert outcome.blocks_release is (expected == "failed")


def test_plainly_selected_percentage_columns_are_checked_row_by_row(percent_upload) -> None:
    validated, compiled = prepare({"ir_version": 1, "source_table": "discounts",
                                   "columns": [{"table": "discounts", "column": "region"},
                                               {"table": "discounts", "column": "Share %"}]})
    rows_ok = [("Westbrook", 40), ("Eastport", 60)]
    assert impossible_percentage(validated, compiled, result(["region", "Share %"], rows_ok), CONFIG).outcome == "passed"
    rows_bad = [("Westbrook", 40), ("Eastport", 160)]
    assert impossible_percentage(validated, compiled, result(["region", "Share %"], rows_bad), CONFIG).outcome == "failed"


def test_a_sum_of_percentages_and_other_columns_are_not_this_checks_job(percent_upload) -> None:
    # A sum of percentages is an aggregate-type problem (TMP-23a, non-goal); rates are not percentages.
    for measure in (agg("sum", "discounts", "discount_pct"), agg("max", "discounts", "margin rate")):
        validated, compiled = prepare({"ir_version": 1, "source_table": "discounts", "aggregations": [measure]})
        outcome = impossible_percentage(validated, compiled, result(["value"], [(500,)]), CONFIG)
        assert outcome.outcome == "passed" and outcome.detail.startswith("Not applicable")


def test_the_range_comes_from_configuration(percent_upload) -> None:
    validated, compiled = prepare({"ir_version": 1, "source_table": "discounts",
                                   "aggregations": [agg("max", "discounts", "discount_pct")]})
    loose = config(impossible_percentage__max=200)
    assert impossible_percentage(validated, compiled, result(["value"], [(150,)]), loose).outcome == "passed"


# --- row_multiplication -----------------------------------------------------------------------

SUM_BY_CITY = {"ir_version": 1, "source_table": "orders", "joins": ["orders_to_customers"],
               "aggregations": [agg("sum", "orders", "amount", "total")],
               "group_by": [{"table": "customers", "column": "city"}]}
# Each customer row repeats once per order, so a count of customers through the join is inflated.
COUNT_CUSTOMERS_VIA_ORDERS = {"ir_version": 1, "source_table": "customers", "joins": ["orders_to_customers"],
                              "aggregations": [agg("count", "customers", "customer_id", "customers")],
                              "group_by": [{"table": "customers", "column": "segment"}]}


def test_a_many_to_one_join_does_not_multiply_rows(sample, execution_spy) -> None:
    validated, compiled = prepare(SUM_BY_CITY)
    outcome = row_multiplication(validated, compiled, result(["city", "total"], [("x", 1.0)]), CONFIG)
    assert outcome.outcome == "passed" and outcome.detail is None
    assert [p for p, _ in execution_spy.statements] == ["helper"]  # one gated helper SELECT (H3, RC-23)


def test_a_join_that_repeats_measured_rows_fails(sample) -> None:
    validated, compiled = prepare(COUNT_CUSTOMERS_VIA_ORDERS)
    outcome = row_multiplication(validated, compiled, result(["segment", "customers"], [("x", 1)]), CONFIG)
    assert outcome.outcome == "failed" and outcome.blocks_release
    assert "'customers'" in outcome.detail


def test_the_multiplication_threshold_both_sides(sample) -> None:
    validated, compiled = prepare(COUNT_CUSTOMERS_VIA_ORDERS)
    counted = base.run_helper_select(helper_sql(compiled, ["customers"])).rows[0]
    ratio = counted[0] / counted[1]
    assert ratio > 1.0
    res = result(["segment", "customers"], [("x", 1)])
    assert row_multiplication(validated, compiled, res, config(row_multiplication__max_ratio=ratio)).outcome == "passed"
    assert row_multiplication(validated, compiled, res,
                              config(row_multiplication__max_ratio=ratio - 0.01)).outcome == "failed"


def test_duplicate_insensitive_measures_and_plans_without_joins_do_not_apply(sample, execution_spy) -> None:
    for plan in (
        {**COUNT_CUSTOMERS_VIA_ORDERS, "aggregations": [agg("count_distinct", "customers", "customer_id", "n")]},
        {**COUNT_CUSTOMERS_VIA_ORDERS, "aggregations": [agg("max", "orders", "amount", "n")]},
        {"ir_version": 1, "source_table": "customers",
         "aggregations": [{"kind": "term", "name": "active customer", "alias": "n"}],
         "group_by": [{"table": "customers", "column": "city"}]},
        {"ir_version": 1, "source_table": "orders", "aggregations": [agg("sum", "orders", "amount")]},
    ):
        validated, compiled = prepare(plan)
        outcome = row_multiplication(validated, compiled, result(["n"], [(1,)]), CONFIG)
        assert outcome.outcome == "passed" and outcome.detail.startswith("Not applicable")
    execution_spy.assert_nothing_ran()


def test_helper_keeps_the_joins_and_filters_and_drops_grouping(sample) -> None:
    validated, compiled = prepare({**SUM_BY_CITY, "order_by": [{"alias": "total", "direction": "desc"}], "limit": 3,
                                   "filters": [{"kind": "relative_date",
                                                "column": {"table": "orders", "column": "order_date"},
                                                "last": 90, "unit": "day"}]})
    sql = helper_sql(compiled, ["orders"])
    assert "INNER JOIN" in sql and "WHERE" in sql and "rowid" in sql
    assert not re.search(r"GROUP BY|ORDER BY|LIMIT", sql)


def test_a_failed_helper_query_is_unavailable_not_blocking(sample, monkeypatch) -> None:
    def broken(sql, **kwargs):
        raise QueryDatabaseError("BinderException", "something went wrong")

    monkeypatch.setattr(base, "run_helper_select", broken)
    validated, compiled = prepare(SUM_BY_CITY)
    outcome = row_multiplication(validated, compiled, result(["city", "total"], [("x", 1.0)]), CONFIG)
    assert outcome.outcome == "unavailable" and not outcome.blocks_release


# --- messages hold no row values (H4) ----------------------------------------------------------

def test_failure_messages_hold_no_row_values(percent_upload) -> None:
    validated, compiled = prepare({"ir_version": 1, "source_table": "discounts",
                                   "columns": [{"table": "discounts", "column": "region"},
                                               {"table": "discounts", "column": "discount_pct"}]})
    rows = [("Westbrook", 12.5), ("Eastport", 987.654)]
    outcomes = run_base_checks(validated, compiled, result(["region", "discount_pct"], rows))
    failed = [o for o in outcomes if o.outcome == "failed"]
    assert [o.check for o in failed] == ["impossible_percentage"]
    for outcome in outcomes:
        text = outcome.detail or ""
        for value in ("Westbrook", "Eastport", "987", "12.5"):
            assert value not in text


def test_row_multiplication_message_holds_no_counts(sample) -> None:
    validated, compiled = prepare(COUNT_CUSTOMERS_VIA_ORDERS)
    outcome = row_multiplication(validated, compiled, result(["segment", "customers"], [("x", 1)]), CONFIG)
    assert not re.search(r"\d", outcome.detail)


# --- in the pipeline: a failed check releases no number; outcomes are audited (H5, H10) -------

def test_a_failed_check_stops_the_answer_and_is_audited(sample) -> None:
    mock = MockProvider([CLEAR] + [COUNT_CUSTOMERS_VIA_ORDERS] * 3)
    outcome = run_question("q-fanout", "How many customers per segment?", mock, today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "checks"
    assert outcome.failure.message == REASONS["checks"] and not re.search(r"\d", outcome.failure.message)
    assert len(mock.calls) == 4  # a failed check is a correction signal: 3 attempts (TMP-19)
    events = [s.event for s in AuditStore().read("q-fanout") if s.event.event_type == "check_result" and s.event.check in ("empty_result", "impossible_percentage", "row_multiplication")]
    assert [(e.check, e.outcome, e.passed) for e in events if e.attempt == 1] == [
        ("empty_result", "passed", True), ("impossible_percentage", "passed", True),
        ("row_multiplication", "failed", False)]
    assert {e.config_version for e in events} == {CONFIG.version}


def test_an_unavailable_mandatory_check_stops_with_honest_failure(sample, monkeypatch) -> None:
    # Owner decision 5A on #32 (replaces #28's "unavailable does not block"): row_multiplication
    # is mandatory for a join, so its unavailable outcome stops the run. No retry, no number.
    monkeypatch.setattr(base, "run_helper_select",
                        lambda sql, **kw: (_ for _ in ()).throw(QueryDatabaseError("IOException", "x")))
    mock = MockProvider([CLEAR, SUM_BY_CITY])
    outcome = run_question("q-unavail", "Total by city?", mock, today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "checks_unavailable"
    assert outcome.failure.message == REASONS["checks_unavailable"] and not re.search(r"\d", outcome.failure.message)
    assert outcome.attempts == 1 and len(mock.calls) == 2
    events = {s.event.check: s.event for s in AuditStore().read("q-unavail") if s.event.event_type == "check_result"}
    assert (events["row_multiplication"].outcome, events["row_multiplication"].passed) == ("unavailable", False)


def test_an_error_inside_one_check_is_that_checks_outcome(sample, monkeypatch) -> None:
    # Narrow error handling (owner decision on #28): a check that raises is recorded as its own
    # "unavailable" outcome; the other checks still run and are recorded.
    def broken(*args, **kwargs):
        raise ValueError("unexpected")

    monkeypatch.setitem(base.BASE_CHECKS, "impossible_percentage", broken)
    outcome = run_question("q-broken", "Total by city?", MockProvider([CLEAR, SUM_BY_CITY]), today=TODAY)
    assert outcome.answer is not None
    events = [s.event for s in AuditStore().read("q-broken") if s.event.event_type == "check_result" and s.event.check in ("empty_result", "impossible_percentage", "row_multiplication")]
    assert [(e.check, e.outcome) for e in events] == [
        ("empty_result", "passed"), ("impossible_percentage", "unavailable"), ("row_multiplication", "passed")]
    assert events[1].detail == "The check could not run (ValueError)."


def test_a_failed_outcome_is_kept_when_another_check_raises(sample, monkeypatch) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setitem(base.BASE_CHECKS, "empty_result", broken)
    outcome = run_question("q-keep", "Customers per segment?",
                           MockProvider([CLEAR] + [COUNT_CUSTOMERS_VIA_ORDERS] * 3), today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "checks"
    events = [s.event for s in AuditStore().read("q-keep")
              if s.event.event_type == "check_result" and s.event.attempt == 1 and s.event.check in ("empty_result", "impossible_percentage", "row_multiplication")]
    assert [(e.check, e.outcome) for e in events] == [
        ("empty_result", "unavailable"), ("impossible_percentage", "passed"), ("row_multiplication", "failed")]


def test_no_model_judges_the_result() -> None:
    import ast

    source = Path(base.__file__).read_text(encoding="utf-8")
    modules = {n.module for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ImportFrom) and n.module}
    assert not any(m.startswith("app.llm") or "planner" in m or "ambiguity" in m for m in modules)
