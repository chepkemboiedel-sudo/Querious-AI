"""Issue #32 (TMP-23a): Medium-risk result checks (US-11, RC-18, RC-23; H3, H4, H5, H6, H10).

Thresholds are the owner's OD-5 decision on #32 ("all recommendations", 1A-6A). Each check is
tested on pass, fail, warning and unavailable; a Medium plan fixture shows the mandatory checks
run before an answer is released; a blank-values fixture gives the flow-D warning. Every
pipeline test uses the mock provider (AR-11).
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
from app.pipeline.checks import ChecksConfigError, medium
from app.pipeline.checks.medium import (
    MEDIUM_CHECKS,
    MediumChecksConfig,
    load_config,
    run_medium_checks,
)
from app.pipeline.compiler import compile_plan
from app.pipeline.executor import QueryDatabaseError, QueryResult, run_select
from app.pipeline.question import REASONS, run_question
from app.pipeline.schema_profile import ColumnProfile, TableProfile
from app.pipeline.validator import validate_plan
from app.semantic.loader import load_section

TODAY = dt.date(2026, 12, 10)
CLEAR = {"ambiguous": False, "alternatives": []}
CONFIG = load_config()
REPO_LAYER = Path(__file__).resolve().parents[2] / "semantic_layer.yaml"

# Synthetic data (POLICY D-3). Row 2 has a blank region and amount; row 3 a blank status.
SALES_CSV = (b"order_id,customer_id,region,status,amount,discount_pct,order_date,shipped_at\n"
             b"1,7,North,shipped,10.5,10,2025-01-15,2025-01-16 10:00:00\n"
             b"2,8,,shipped,,20,2025-02-10,2025-02-11 09:30:00\n"
             b"3,9,South,,30,15,2025-03-20,2025-03-21 16:45:00\n"
             b"4,9,South,returned,40,5,2025-03-28,2025-03-29 08:00:00\n")
VALUES = ("North", "South", "shipped", "returned", "10.5", "2025-01-15")


def col(name: str) -> dict:
    return {"table": "sales", "column": name}


def agg(function: str, column: str | None = None, alias: str = "value") -> dict:
    measure = {"kind": "aggregate", "function": function, "alias": alias}
    if column is not None:
        measure["column"] = col(column)
    return measure


def plan(**parts) -> dict:
    return {"ir_version": 1, "source_table": "sales", **parts}


def between(column: str, low: str, high: str) -> dict:
    return {"kind": "between", "column": col(column), "low": low, "high": high}


COUNT = [agg("count")]
MONTHLY = {"column": col("order_date"), "unit": "month", "alias": "month"}


@pytest.fixture
def sales() -> None:
    loader.load_csv_upload(io.BytesIO(SALES_CSV), "sales.csv")


def prepare(raw: dict):
    tables, layer = loader.active_dataset().tables, loader.active_semantic_layer()
    validated = validate_plan(raw, tables, layer)
    return validated, compile_plan(validated, layer, today=TODAY), tables


def run(raw: dict, name: str, *, result: QueryResult | None = None, config: MediumChecksConfig = CONFIG):
    validated, compiled, tables = prepare(raw)
    result = result or run_select(compiled.sql)
    [outcome] = run_medium_checks(validated, compiled, result, tables, [name], config)
    assert outcome.check == name and outcome.config_version == "medium-checks-v1"
    return outcome


def fake(columns: list[str], rows: list[tuple], truncated: bool = False) -> QueryResult:
    return QueryResult(columns=tuple(columns), rows=rows, row_count=len(rows), truncated=truncated,
                       elapsed_ms=1, purpose="answer")


def config(**changes) -> MediumChecksConfig:
    data = CONFIG.model_dump()
    for path, value in changes.items():
        check, key = path.split("__")
        data["checks"][check][key] = value
    return MediumChecksConfig.model_validate(data)


def broken_helper(monkeypatch) -> None:
    def broken(sql, **kwargs):
        raise QueryDatabaseError("IOException", "x")

    monkeypatch.setattr(medium, "run_helper_select", broken)


# --- configuration (OD-5, 6A) -----------------------------------------------------------------

def test_the_approved_thresholds_come_from_configuration() -> None:
    checks = CONFIG.checks
    assert CONFIG.version == "medium-checks-v1"
    assert checks.aggregate_type.identifier_names == ["id"]
    assert checks.aggregate_type.identifier_suffixes == ["_id", " id"]
    assert checks.null_handling.max_blank_share == 0.0
    assert checks.grouping_grain.one_row_groups is True
    assert checks.date_boundary.tolerance_days == 7
    assert checks.date_boundary.partial_buckets and checks.date_boundary.date_only_end_on_timestamp
    assert list(MEDIUM_CHECKS) == ["aggregate_type", "null_handling", "grouping_grain", "date_boundary"]


@pytest.mark.parametrize(("content", "problem"), [
    ("version: x\nchecks:\n  aggregate_type: {identifier_names: [], identifier_suffixes: []}\n",
     "checks.null_handling: Field required"),
    ("version: [unclosed\n", "while parsing"),
    (None, "No such file or directory"),
])
def test_an_unusable_configuration_stops_startup(tmp_path, monkeypatch, content, problem) -> None:
    from fastapi.testclient import TestClient

    from app.main import app

    bad = tmp_path / "medium_checks.yaml"
    if content is not None:
        bad.write_text(content, encoding="utf-8")
    monkeypatch.setattr(medium, "CONFIG_PATH", bad)
    with pytest.raises(ChecksConfigError) as error:
        with TestClient(app):
            pass  # startup must fail before anything is served
    message = str(error.value)
    assert str(bad) in message and problem in message and "will not start" in message


def test_out_of_range_thresholds_are_refused() -> None:
    with pytest.raises(ValueError):
        config(null_handling__max_blank_share=1.5)
    with pytest.raises(ValueError):
        config(date_boundary__tolerance_days=-1)


# --- aggregate_type ---------------------------------------------------------------------------

@pytest.mark.parametrize(("measure", "expected"), [
    (agg("sum", "amount"), "passed"),
    (agg("sum", "order_id"), "failed"),        # an identifier column
    (agg("avg", "customer_id"), "failed"),
    (agg("max", "order_id"), "passed"),        # min/max/count of an identifier are meaningful
    (agg("sum", "discount_pct"), "failed"),    # adding up percentages
    (agg("avg", "discount_pct"), "passed"),
])
def test_aggregate_type(sales, measure, expected) -> None:
    outcome = run(plan(aggregations=[measure]), "aggregate_type")
    assert outcome.outcome == expected
    if expected == "failed":
        assert "meaningless" in outcome.detail and not re.search(r"\d", outcome.detail)


def test_aggregate_type_fails_a_metric_over_a_non_number_column(tmp_path) -> None:
    tables = [TableProfile("orders", 2, [ColumnProfile("order_id", "BIGINT"), ColumnProfile("customer_id", "BIGINT"),
                                         ColumnProfile("amount", "DOUBLE")]),
              TableProfile("customers", 2, [ColumnProfile("customer_id", "BIGINT")])]
    schema = {t.name: {c.name: c.type for c in t.columns} for t in tables}
    path = tmp_path / "semantic_layer.yaml"
    path.write_text(REPO_LAYER.read_text(encoding="utf-8").split("    terms:")[0] + """    metrics:
      - name: total order amount
        description: The sum of the amount of every order.
        aggregation: sum
        column: orders.amount
""", encoding="utf-8")
    layer = load_section("sample", schema, path)
    validated = validate_plan({"ir_version": 1, "source_table": "orders",
                               "aggregations": [{"kind": "metric", "name": "total order amount", "alias": "t"}]},
                              tables, layer)
    compiled = compile_plan(validated, layer, today=TODAY)
    # The safety net: the column's type, as profiled now, is no longer a number.
    tables[0].columns[2] = ColumnProfile("amount", "VARCHAR")
    [outcome] = run_medium_checks(validated, compiled, fake(["t"], [(1.0,)]), tables, ["aggregate_type"], CONFIG)
    assert outcome.outcome == "failed" and "is not a number column" in outcome.detail


def test_aggregate_type_does_not_apply_without_aggregation(sales) -> None:
    outcome = run(plan(columns=[col("region")]), "aggregate_type")
    assert outcome.outcome == "passed" and outcome.detail.startswith("Not applicable")


# --- null_handling (flow D) -------------------------------------------------------------------

def test_blank_values_in_a_filter_column_give_the_flow_d_warning(sales) -> None:
    outcome = run(plan(aggregations=COUNT, filters=[{"kind": "compare", "column": col("status"),
                                                     "op": "=", "value": "shipped"}]), "null_handling")
    assert outcome.outcome == "warning"
    assert outcome.detail == "Some rows have a blank 'status', so the filter can't match them."


def test_blank_values_in_a_measured_column_are_a_warning(sales) -> None:
    outcome = run(plan(aggregations=[agg("sum", "amount")]), "null_handling")
    assert outcome.outcome == "warning"
    assert outcome.detail == "Some values of 'amount' are blank and were left out."


def test_blank_values_in_a_grouping_column_are_a_warning(sales) -> None:
    outcome = run(plan(columns=[col("region")], aggregations=COUNT, group_by=[col("region")]), "null_handling")
    assert outcome.outcome == "warning"
    assert outcome.detail == "Rows with a blank 'region' are grouped together as blank."


def test_blanks_outside_the_rows_considered_do_not_count(sales) -> None:
    # Amount is blank only in row 2, which the order_id filter leaves out.
    outcome = run(plan(aggregations=[agg("sum", "amount")],
                       filters=[{"kind": "compare", "column": col("order_id"), "op": ">", "value": 2}]),
                  "null_handling")
    assert outcome.outcome == "passed" and outcome.detail is None


def test_no_blank_values_pass(sales) -> None:
    outcome = run(plan(aggregations=COUNT, filters=[between("order_date", "2025-01-01", "2025-12-31")]),
                  "null_handling")
    assert outcome.outcome == "passed"


def test_the_blank_threshold_both_sides(sales) -> None:
    measured = plan(aggregations=[agg("sum", "amount")])  # 1 of 4 rows blank
    assert run(measured, "null_handling", config=config(null_handling__max_blank_share=0.2)).outcome == "warning"
    assert run(measured, "null_handling", config=config(null_handling__max_blank_share=0.25)).outcome == "passed"


def test_null_handling_is_unavailable_when_its_helper_fails(sales, monkeypatch) -> None:
    broken_helper(monkeypatch)
    outcome = run(plan(aggregations=[agg("sum", "amount")]), "null_handling")
    assert outcome.outcome == "unavailable" and outcome.detail == "The blank values could not be counted (QueryDatabaseError)."


def test_null_handling_does_not_apply_to_a_plain_row_count(sales) -> None:
    outcome = run(plan(aggregations=COUNT), "null_handling")
    assert outcome.outcome == "passed" and outcome.detail.startswith("Not applicable")


# --- grouping_grain -----------------------------------------------------------------------

BY_REGION = plan(columns=[col("region")], aggregations=COUNT, group_by=[col("region")])


def test_a_proper_grouping_passes(sales) -> None:
    assert run(BY_REGION, "grouping_grain").outcome == "passed"


def test_a_repeated_group_fails(sales) -> None:
    outcome = run(BY_REGION, "grouping_grain", result=fake(["region", "value"], [("North", 1), ("North", 2)]))
    assert outcome.outcome == "failed" and outcome.detail.startswith("The result repeats a group")


def test_a_grouped_result_at_the_row_limit_is_a_warning(sales) -> None:
    outcome = run(BY_REGION, "grouping_grain",
                  result=fake(["region", "value"], [("North", 1), ("South", 2)], truncated=True))
    assert outcome.outcome == "warning" and "row limit" in outcome.detail


def test_one_row_per_group_is_a_warning(sales) -> None:
    by_order = plan(columns=[col("order_id")], aggregations=[agg("sum", "amount")], group_by=[col("order_id")])
    outcome = run(by_order, "grouping_grain")
    assert outcome.outcome == "warning"
    assert outcome.detail == "Each group holds one row, so grouping by 'order_id' doesn't combine anything."
    assert run(by_order, "grouping_grain", config=config(grouping_grain__one_row_groups=False)).outcome == "passed"


def test_grouping_grain_is_unavailable_when_its_helper_fails(sales, monkeypatch) -> None:
    broken_helper(monkeypatch)
    assert run(BY_REGION, "grouping_grain").outcome == "unavailable"


# --- date_boundary ------------------------------------------------------------------------

@pytest.mark.parametrize(("low", "high", "expected", "detail"), [
    ("2025-01-15", "2025-03-28", "passed", None),                       # exactly the data's dates
    ("2025-01-10", "2025-04-01", "passed", None),                       # within the 7-day tolerance
    ("2025-01-01", "2025-12-31", "warning", "The data for 'order_date' covers only part of the period asked about."),
    ("2026-01-01", "2026-12-31", "warning", "The period asked about for 'order_date' is outside the dates in the data."),
])
def test_the_period_against_the_data(sales, low, high, expected, detail) -> None:
    outcome = run(plan(aggregations=COUNT, filters=[between("order_date", low, high)]), "date_boundary")
    assert (outcome.outcome, outcome.detail) == (expected, detail)


def test_the_tolerance_both_sides(sales) -> None:
    asked = plan(aggregations=COUNT, filters=[between("order_date", "2025-01-15", "2025-04-04")])  # 7 days over
    assert run(asked, "date_boundary").outcome == "passed"
    assert run(asked, "date_boundary", config=config(date_boundary__tolerance_days=6)).outcome == "warning"


def test_a_relative_period_outside_the_data(sales) -> None:
    last_90 = {"kind": "relative_date", "column": col("order_date"), "last": 90, "unit": "day"}
    outcome = run(plan(aggregations=COUNT, filters=[last_90]), "date_boundary")
    assert outcome.outcome == "warning" and "outside the dates" in outcome.detail


def test_incomplete_first_and_last_buckets_are_a_warning(sales) -> None:
    outcome = run(plan(aggregations=COUNT, time_bucket=MONTHLY), "date_boundary")
    assert outcome.outcome == "warning"
    assert outcome.detail == "The first month has only part of its days. The last month has only part of its days."
    assert run(plan(aggregations=COUNT, time_bucket=MONTHLY), "date_boundary",
               config=config(date_boundary__partial_buckets=False)).outcome == "passed"


def test_a_date_only_end_on_a_timestamp_column_is_a_warning(sales) -> None:
    outcome = run(plan(aggregations=COUNT, filters=[between("shipped_at", "2025-01-10", "2025-03-29")]),
                  "date_boundary")
    assert outcome.outcome == "warning"
    assert outcome.detail == "The end date for 'shipped_at' has no time, so most of that last day is left out."


def test_date_boundary_is_unavailable_when_its_helper_fails(sales, monkeypatch) -> None:
    broken_helper(monkeypatch)
    assert run(plan(aggregations=COUNT, time_bucket=MONTHLY), "date_boundary").outcome == "unavailable"


def test_date_boundary_does_not_apply_without_dates(sales) -> None:
    outcome = run(plan(aggregations=[agg("sum", "amount")]), "date_boundary")
    assert outcome.outcome == "passed" and outcome.detail.startswith("Not applicable")


# --- messages hold no row values or counts (H4) -------------------------------------------------

def test_no_detail_holds_row_values_or_counts(sales) -> None:
    raw = plan(columns=[col("region")], aggregations=[agg("sum", "amount", "total")], group_by=[col("region")],
               filters=[{"kind": "compare", "column": col("status"), "op": "=", "value": "shipped"},
                        between("order_date", "2025-01-01", "2025-12-31")], time_bucket=MONTHLY)
    validated, compiled, tables = prepare(raw)
    outcomes = run_medium_checks(validated, compiled, run_select(compiled.sql), tables, list(MEDIUM_CHECKS), CONFIG)
    assert {o.outcome for o in outcomes} >= {"warning"}
    for outcome in outcomes:
        text = outcome.detail or ""
        assert not any(value in text for value in VALUES) and not re.search(r"\d", text)


# --- in the pipeline (US-11, H5, H6, H10) -----------------------------------------------------

def check_events(question_id: str) -> list:
    return [s.event for s in AuditStore().read(question_id) if s.event.event_type == "check_result"]


def test_a_medium_plan_runs_its_mandatory_checks_before_release(sales, execution_spy) -> None:
    raw = plan(columns=[col("region")], aggregations=[agg("sum", "amount", "total")], group_by=[col("region")])
    outcome = run_question("q-medium", "Total amount by region?", MockProvider([CLEAR, raw]), today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 1  # warnings are released, no retry
    events = check_events("q-medium")
    medium_events = {e.check: e for e in events if e.config_version == "medium-checks-v1"}
    # Mandatory for this Medium plan: aggregate_type, null_handling, grouping_grain (no dates).
    assert list(medium_events) == ["aggregate_type", "null_handling", "grouping_grain"]
    assert medium_events["null_handling"].outcome == "warning"
    [risk] = [s.event for s in AuditStore().read("q-medium") if s.event.event_type == "risk_classification"]
    mandatory = {c["check"] for c in risk.checks if c["mandatory"] and c["implemented"]}
    assert set(medium_events) == mandatory & set(MEDIUM_CHECKS) and risk.registry_version == "check-registry-v3"
    # Helper SELECTs went through the executor's gate; one answer SELECT; no extra attempt (RC-23).
    purposes = [p for p, _ in execution_spy.statements]
    assert purposes.count("answer") == 1 and "helper" in purposes


def test_a_low_plan_does_not_run_the_medium_checks(sales) -> None:
    run_question("q-low", "How many sales?", MockProvider([CLEAR, plan(aggregations=COUNT)]), today=TODAY)
    assert {e.check for e in check_events("q-low")} == {"empty_result", "impossible_percentage", "row_multiplication"}


def test_a_failed_medium_check_is_a_correction_signal(sales) -> None:
    bad = plan(aggregations=[agg("sum", "order_id", "total")])
    good = plan(aggregations=[agg("sum", "amount", "total")])
    mock = MockProvider([CLEAR, bad, good])
    outcome = run_question("q-fix", "Total?", mock, today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 2
    first = [e for e in check_events("q-fix") if e.attempt == 1 and e.check == "aggregate_type"]
    assert [e.outcome for e in first] == ["failed"]


def test_an_unavailable_mandatory_medium_check_is_honest_failure(sales, monkeypatch) -> None:
    broken_helper(monkeypatch)
    mock = MockProvider([CLEAR, plan(aggregations=[agg("sum", "amount", "total")])])
    outcome = run_question("q-unavail-m", "Total?", mock, today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "checks_unavailable"
    assert outcome.failure.message == REASONS["checks_unavailable"] and not re.search(r"\d", outcome.failure.message)
    assert outcome.attempts == 1 and len(mock.calls) == 2  # not a correction signal: no retry
    [event] = [e for e in check_events("q-unavail-m") if e.check == "null_handling"]
    assert event.outcome == "unavailable"
    errors = [s.event for s in AuditStore().read("q-unavail-m") if s.event.event_type == "error"]
    assert errors and errors[-1].message.startswith("Mandatory checks could not run: null_handling")


def test_an_unavailable_check_that_is_not_mandatory_does_not_block(sales, monkeypatch) -> None:
    # A Low plan: the Medium checks are not mandatory, and an error in a non-applicable base
    # check (impossible_percentage) does not stop the answer.
    from app.pipeline.checks import base

    def broken(*args, **kwargs):
        raise ValueError("unexpected")

    monkeypatch.setitem(base.BASE_CHECKS, "impossible_percentage", broken)
    outcome = run_question("q-low-u", "How many sales?", MockProvider([CLEAR, plan(aggregations=COUNT)]), today=TODAY)
    assert outcome.answer is not None


def test_an_error_inside_a_medium_check_is_its_unavailable_outcome(sales, monkeypatch) -> None:
    def broken(ctx):
        raise ValueError("unexpected")

    monkeypatch.setitem(medium.MEDIUM_CHECKS, "aggregate_type", broken)
    outcome = run(plan(aggregations=[agg("sum", "amount")]), "aggregate_type")
    assert (outcome.outcome, outcome.detail) == ("unavailable", "The check could not run (ValueError).")


@pytest.mark.parametrize(("module", "check", "raw"), [
    ("medium", "null_handling", plan(aggregations=[agg("sum", "amount", "total")])),
    ("base", "empty_result", plan(aggregations=[agg("count")])),
])
def test_a_mandatory_check_turned_off_in_its_configuration_is_honest_failure(sales, monkeypatch, module, check,
                                                                           raw) -> None:
    from app.pipeline.checks import base

    if module == "medium":
        off = config(null_handling__enabled=False)
        monkeypatch.setattr(medium, "load_config", lambda path=None: off)
    else:
        data = base.load_config().model_dump()
        data["checks"]["empty_result"]["enabled"] = False
        off = base.BaseChecksConfig.model_validate(data)
        monkeypatch.setattr(base, "load_config", lambda path=None: off)
    mock = MockProvider([CLEAR, raw])
    outcome = run_question("q-off", "Total?", mock, today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "checks_unavailable"
    assert outcome.attempts == 1 and len(mock.calls) == 2
    [event] = [e for e in check_events("q-off") if e.check == check]
    assert (event.outcome, event.detail) == ("unavailable", "The check is turned off in the configuration.")


def test_medium_checks_call_no_model() -> None:
    import ast

    tree = ast.parse(Path(medium.__file__).read_text(encoding="utf-8"))
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not any(m.startswith(("app.llm", "app.pipeline.planner", "app.pipeline.ambiguity")) for m in modules)
    assert question.MEDIUM_RESULT_CHECKS is run_medium_checks
