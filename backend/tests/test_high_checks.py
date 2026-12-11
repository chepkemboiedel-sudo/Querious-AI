"""Issue #33 (TMP-23b): High-risk result checks (US-11, RC-18, RC-23; H3, H4, H5, H6, H10).

Checks and thresholds are the owner's OD-5 decision on #33 ("all recommendations": 1A, 2 as
proposed, 3 with chosen_meaning, 4 as proposed, 5A). Each check is tested on pass, fail and
unavailable (and warning where it has one), using the sample's declared join
``orders_to_customers``; small synthetic copies of the sample (POLICY D-3) give the
join-multiplication, unmatched-row and blank-key cases. An execution spy shows the helper SELECTs
go through the executor. Every pipeline test uses the mock provider (AR-11).
"""

from __future__ import annotations

import ast
import datetime as dt
import re
from pathlib import Path

import pytest

from app.audit.events import AuditStore
from app.llm.mock import MockProvider
from app.pipeline import loader, question
from app.pipeline.checks import ChecksConfigError, high
from app.pipeline.checks.high import HIGH_CHECKS, HighChecksConfig, load_config, run_high_checks
from app.pipeline.compiler import compile_plan
from app.pipeline.executor import QueryDatabaseError, QueryResult, run_select
from app.pipeline.question import REASONS, continue_question, run_question
from app.pipeline.validator import validate_plan
from tests.test_ambiguity import AMBIGUOUS as AMBIGUOUS_SAMPLE
from tests.test_ambiguity import BY_CITY, PLAN_BY_CITY, PLAN_BY_SEGMENT, QUESTION

TODAY = dt.date(2026, 12, 10)
CLEAR = {"ambiguous": False, "alternatives": []}
CONFIG = load_config()
JOIN = ["orders_to_customers"]

CUSTOMERS_HEADER = "customer_id,customer_name,city,segment,signup_date\n"
ORDERS_HEADER = "order_id,customer_id,order_date,category,status,amount\n"


def customers(*rows: tuple) -> str:
    return CUSTOMERS_HEADER + "".join(f"{cid},Name {i},City {cid},Segment {cid},2025-01-0{i % 9 + 1}\n"
                                      for i, cid in enumerate(rows))


def orders(*rows: tuple[str, float]) -> str:
    return ORDERS_HEADER + "".join(f"{100 + i},{cid},2026-11-{10 + i},Home,completed,{amount}\n"
                                   for i, (cid, amount) in enumerate(rows))


# Synthetic copies of the sample's two tables (POLICY D-3), one problem each.
DATASETS = {
    "clean": (customers(1, 2, 3), orders(("1", 10.0), ("1", 20.0), ("2", 30.0), ("3", 40.0))),
    # Key 1 repeats in both tables: the join repeats rows (fan-out).
    "fanout": (customers(1, 1, 2), orders(("1", 10.0), ("1", 20.0), ("2", 30.0))),
    # Both tables repeat keys (customers 5, orders 1), but no order matches the repeated customer:
    # the declared join is many-to-many, though this answer's rows do not repeat.
    "latent": (customers(1, 2, 5, 5), orders(("1", 10.0), ("1", 20.0), ("2", 30.0))),
    # An order whose customer does not exist: the inner join leaves it out.
    "orphan": (customers(1, 2), orders(("1", 10.0), ("2", 30.0), ("9", 50.0))),
    # An order with a blank customer: the inner join leaves it out.
    "blank": (customers(1, 2), orders(("1", 10.0), ("", 25.0), ("2", 30.0))),
    # Customers repeat a key, orders do not: one-to-many, allowed by unique_side "any".
    "right_dup": (customers(1, 1, 2), orders(("1", 10.0), ("2", 30.0))),
}
VALUES = ("City 1", "City 2", "Segment 1", "Name 1", "10.0", "2026-11")


@pytest.fixture
def dataset(tmp_path, monkeypatch):
    """Load one of the synthetic datasets as the sample (same tables, same declared join)."""
    def load(name: str) -> None:
        folder = tmp_path / f"sample-{name}"
        folder.mkdir()
        people, sales = DATASETS[name]
        (folder / "customers.csv").write_text(people, encoding="utf-8")
        (folder / "orders.csv").write_text(sales, encoding="utf-8")
        monkeypatch.setattr(loader, "SAMPLE_DIR", folder)
        loader.load_sample()
    return load


@pytest.fixture
def sample() -> None:
    loader.load_sample()


def col(table: str, column: str) -> dict:
    return {"table": table, "column": column}


AMOUNT = col("orders", "amount")
CITY = col("customers", "city")
SEGMENT = col("customers", "segment")


def agg(function: str, column: dict | None = AMOUNT, alias: str = "value") -> dict:
    measure = {"kind": "aggregate", "function": function, "alias": alias}
    if column is not None:
        measure["column"] = column
    return measure


def plan(**parts) -> dict:
    return {"ir_version": 1, "source_table": "orders", **parts}


SUM_BY_CITY = plan(joins=JOIN, columns=[CITY], aggregations=[agg("sum", alias="total")], group_by=[CITY])
COUNT_BY_SEGMENT = plan(joins=JOIN, columns=[SEGMENT], aggregations=[agg("count", None, "orders")],
                        group_by=[SEGMENT])
SUM_JOINED = plan(joins=JOIN, aggregations=[agg("sum", alias="total")])
SUM_ALONE = plan(aggregations=[agg("sum", alias="total")])
TERM = {"ir_version": 1, "source_table": "customers",
        "aggregations": [{"kind": "term", "name": "active customer", "alias": "active"}]}


def prepare(raw: dict):
    tables, layer = loader.active_dataset().tables, loader.active_semantic_layer()
    validated = validate_plan(raw, tables, layer)
    return validated, compile_plan(validated, layer, today=TODAY), tables


def run(raw: dict, name: str, *, result: QueryResult | None = None, interpretation=None,
        config: HighChecksConfig = CONFIG):
    validated, compiled, tables = prepare(raw)
    result = result or run_select(compiled.sql)
    [outcome] = run_high_checks(validated, compiled, result, tables, [name], interpretation, config)
    assert outcome.check == name and outcome.config_version == "high-checks-v1"
    return outcome


def fake(columns: list[str], rows: list[tuple], truncated: bool = False) -> QueryResult:
    return QueryResult(columns=tuple(columns), rows=rows, row_count=len(rows), truncated=truncated,
                       elapsed_ms=1, purpose="answer")


def config(**changes) -> HighChecksConfig:
    data = CONFIG.model_dump()
    for path, value in changes.items():
        check, key = path.split("__")
        data["checks"][check][key] = value
    return HighChecksConfig.model_validate(data)


def broken_helper(monkeypatch) -> None:
    def broken(sql, **kwargs):
        raise QueryDatabaseError("IOException", "x")

    monkeypatch.setattr(high, "run_helper_select", broken)


def no_digits_or_values(text: str | None) -> bool:
    text = text or ""
    return not re.search(r"\d", text) and not any(value in text for value in VALUES)


# --- configuration (OD-5, 5A) -----------------------------------------------------------------

def test_the_approved_checks_and_thresholds_come_from_configuration() -> None:
    checks = CONFIG.checks
    assert CONFIG.version == "high-checks-v1"
    assert checks.join_cardinality.unique_side == "any"                                   # 1A
    assert checks.join_cardinality.max_unmatched_share == 0.0                              # any
    assert checks.join_cardinality.max_blank_key_share == 0.0
    assert (checks.reconciliation.group_totals, checks.reconciliation.join_totals,
            checks.reconciliation.term_definition) == (True, True, True)                   # 2
    assert checks.reconciliation.sum_relative_tolerance == 1e-9
    assert checks.chosen_meaning.enabled                                                   # 3
    assert list(HIGH_CHECKS) == ["join_cardinality", "reconciliation", "chosen_meaning"]


@pytest.mark.parametrize(("content", "problem"), [
    ("version: x\nchecks:\n  chosen_meaning: {enabled: true}\n", "checks.join_cardinality: Field required"),
    ("version: [unclosed\n", "while parsing"),
    (None, "No such file or directory"),
])
def test_an_unusable_configuration_stops_startup(tmp_path, monkeypatch, content, problem) -> None:
    from fastapi.testclient import TestClient

    from app.main import app

    bad = tmp_path / "high_checks.yaml"
    if content is not None:
        bad.write_text(content, encoding="utf-8")
    monkeypatch.setattr(high, "CONFIG_PATH", bad)
    with pytest.raises(ChecksConfigError) as error:
        with TestClient(app):
            pass  # startup must fail before anything is served
    message = str(error.value)
    assert str(bad) in message and problem in message and "will not start" in message


def test_out_of_range_thresholds_are_refused() -> None:
    with pytest.raises(ValueError):
        config(join_cardinality__unique_side="left")
    with pytest.raises(ValueError):
        config(join_cardinality__max_unmatched_share=1.5)
    with pytest.raises(ValueError):
        config(reconciliation__sum_relative_tolerance=0.5)


# --- join_cardinality (declared keys, whole tables) ---------------------------------------------

def test_the_sample_join_passes_its_cardinality_check(dataset, execution_spy) -> None:
    dataset("clean")
    outcome = run(SUM_BY_CITY, "join_cardinality")
    assert (outcome.outcome, outcome.detail) == ("passed", None)
    helpers = [sql for purpose, sql in execution_spy.statements if purpose == "helper"]
    assert helpers and all(sql.lstrip().upper().startswith("SELECT") for sql in helpers)


@pytest.mark.parametrize("name", ["fanout", "latent"])
def test_a_many_to_many_join_fails(dataset, name) -> None:
    dataset(name)
    outcome = run(SUM_BY_CITY, "join_cardinality")
    assert outcome.outcome == "failed"
    assert outcome.detail == "The join 'orders_to_customers' repeats key values on both sides, so it repeats rows."


def test_unique_side_any_allows_one_to_many_and_right_requires_the_right_side(dataset) -> None:
    dataset("right_dup")
    assert run(SUM_BY_CITY, "join_cardinality").outcome == "passed"
    strict = run(SUM_BY_CITY, "join_cardinality", config=config(join_cardinality__unique_side="right"))
    assert strict.outcome == "failed" and "'customers', the side that must be unique" in strict.detail


def test_rows_without_a_match_give_a_warning(dataset) -> None:
    dataset("orphan")
    outcome = run(SUM_BY_CITY, "join_cardinality")
    assert outcome.outcome == "warning"
    assert outcome.detail == "Some rows of 'orders' have no matching 'customers' and are left out."


def test_blank_join_keys_give_a_warning(dataset) -> None:
    dataset("blank")
    outcome = run(SUM_BY_CITY, "join_cardinality")
    assert outcome.outcome == "warning"
    assert outcome.detail == "Rows of 'orders' with a blank 'customer_id' are left out by the join."


def test_the_warning_thresholds_come_from_configuration(dataset) -> None:
    dataset("orphan")  # one order in three has no customer
    relaxed = config(join_cardinality__max_unmatched_share=0.5)
    assert run(SUM_BY_CITY, "join_cardinality", config=relaxed).outcome == "passed"


def test_a_term_join_is_checked_too(dataset) -> None:
    dataset("latent")
    assert run(TERM, "join_cardinality").outcome == "failed"


def test_join_cardinality_does_not_apply_without_a_join(dataset, execution_spy) -> None:
    dataset("clean")
    outcome = run(SUM_ALONE, "join_cardinality")
    assert outcome.outcome == "passed" and outcome.detail.startswith("Not applicable")
    assert not [p for p, _ in execution_spy.statements if p == "helper"]


def test_join_cardinality_is_unavailable_when_its_helper_fails(dataset, monkeypatch) -> None:
    dataset("clean")
    validated, compiled, tables = prepare(SUM_BY_CITY)
    result = run_select(compiled.sql)
    broken_helper(monkeypatch)
    [outcome] = run_high_checks(validated, compiled, result, tables, ["join_cardinality"], None, CONFIG)
    assert (outcome.outcome, outcome.detail) == ("unavailable", "The join keys could not be counted (QueryDatabaseError).")


# --- reconciliation (independent recount) -----------------------------------------------------

@pytest.mark.parametrize("raw", [SUM_BY_CITY, COUNT_BY_SEGMENT, SUM_JOINED])
def test_the_sample_reconciles(dataset, raw) -> None:
    dataset("clean")
    assert run(raw, "reconciliation") == run(raw, "reconciliation")  # deterministic
    assert (run(raw, "reconciliation").outcome, run(raw, "reconciliation").detail) == ("passed", None)


def test_groups_that_do_not_add_up_to_the_total_fail(dataset) -> None:
    dataset("clean")
    wrong = fake(["city", "total"], [("City 1", 30.0), ("City 2", 30.0), ("City 3", 41.0)])
    outcome = run(SUM_BY_CITY, "reconciliation", result=wrong)
    assert outcome.outcome == "failed" and outcome.detail == "The groups of 'total' do not add up to its total."


def test_sums_may_differ_by_rounding_only(dataset) -> None:
    dataset("clean")
    rounding = fake(["city", "total"], [("City 1", 30.0 + 1e-12), ("City 2", 30.0), ("City 3", 40.0)])
    assert run(SUM_BY_CITY, "reconciliation", result=rounding).outcome == "passed"
    off = fake(["city", "total"], [("City 1", 30.0 + 1e-6), ("City 2", 30.0), ("City 3", 40.0)])
    assert run(SUM_BY_CITY, "reconciliation", result=off).outcome == "failed"


def test_a_join_that_inflates_a_total_fails(dataset) -> None:
    dataset("fanout")
    outcome = run(SUM_JOINED, "reconciliation")
    assert outcome.outcome == "failed"
    assert outcome.detail == "The join makes the total of 'total' larger than the same total from 'orders' alone."


@pytest.mark.parametrize("name", ["orphan", "blank"])
def test_a_join_that_leaves_rows_out_gives_a_warning(dataset, name) -> None:
    dataset(name)
    outcome = run(SUM_JOINED, "reconciliation")
    assert outcome.outcome == "warning"
    assert outcome.detail == "Some rows of 'orders' have no match in the join, so the total of 'total' leaves them out."


FILTERED_BY_CITY = plan(joins=JOIN, aggregations=[agg("sum", alias="total")],
                       filters=[{"kind": "compare", "column": CITY, "op": "=", "value": "City 1"}])


@pytest.mark.parametrize(("name", "expected"), [("clean", "passed"), ("orphan", "passed"), ("fanout", "failed")])
def test_a_filter_on_the_joined_table_is_recounted_with_a_semi_join(dataset, execution_spy, name, expected) -> None:
    # Owner decision on #33 (a): "total amount for customers in City X" is recounted from
    # orders alone, keeping only the orders whose customer_id is among the filtered customers.
    dataset(name)
    outcome = run(FILTERED_BY_CITY, "reconciliation")
    assert outcome.outcome == expected
    helpers = [sql for purpose, sql in execution_spy.statements if purpose == "helper"]
    assert any(" IN (SELECT " in sql.upper() for sql in helpers)


def test_a_filter_with_no_direct_join_cannot_be_recounted(dataset, monkeypatch) -> None:
    dataset("clean")

    def no_direct_join(ctx, table, other):
        raise high._CannotRecount

    monkeypatch.setattr(high, "_join_keys", no_direct_join)
    outcome = run(FILTERED_BY_CITY, "reconciliation")
    assert (outcome.outcome, outcome.detail) == (
        "unavailable", "The totals of this plan cannot be recounted independently.")


@pytest.mark.parametrize("name", ["clean", "fanout"])
def test_only_the_sum_and_count_measures_are_recounted(dataset, name) -> None:
    # Owner decision on #33 (d): a joined plan that mixes sum with avg recounts the sum.
    dataset(name)
    raw = plan(joins=JOIN, aggregations=[agg("sum", alias="total"), agg("avg", alias="mean")])
    outcome = run(raw, "reconciliation")
    assert outcome.outcome == ("passed" if name == "clean" else "failed")
    if name == "fanout":
        assert "'total'" in outcome.detail and "'mean'" not in outcome.detail


def test_a_term_matches_its_definition(dataset) -> None:
    dataset("clean")
    assert (run(TERM, "reconciliation").outcome, run(TERM, "reconciliation").detail) == ("passed", None)


def test_a_term_that_does_not_match_its_definition_fails(dataset) -> None:
    dataset("clean")
    outcome = run(TERM, "reconciliation", result=fake(["active"], [(1,)]))
    assert outcome.outcome == "failed"
    assert outcome.detail == "The term 'active customer' does not match its definition when counted independently."


PARTIAL_GROUPS = ("The groups of 'total' could not be checked against its total, because the answer shows "
                  "only some of the groups.")
BY_CATEGORY = plan(columns=[col("orders", "category")], aggregations=[agg("sum", alias="total")],
                   group_by=[col("orders", "category")])


def test_a_top_n_answer_gives_a_warning_not_a_pass(dataset) -> None:
    # Owner decision on #33 (c): shown, recorded as not checked against the total.
    dataset("clean")
    top = {**BY_CATEGORY, "order_by": [{"alias": "total", "direction": "desc"}], "limit": 1}
    assert (run(top, "reconciliation").outcome, run(top, "reconciliation").detail) == ("warning", PARTIAL_GROUPS)


def test_a_truncated_result_gives_a_warning_not_a_pass(dataset) -> None:
    dataset("clean")
    outcome = run(BY_CATEGORY, "reconciliation", result=fake(["category", "total"], [("Home", 1.0)], truncated=True))
    assert (outcome.outcome, outcome.detail) == ("warning", PARTIAL_GROUPS)


GROUPED_TERM = {**TERM, "group_by": [CITY], "columns": [CITY]}
# A term next to a measure that is not recounted: the term is still recounted (decision (b)).
TERM_AND_AVERAGE = {**TERM, "joins": JOIN, "aggregations": [*TERM["aggregations"], agg("avg", alias="mean")]}
FILTERED_TERM = {**TERM, "filters": [{"kind": "compare", "column": CITY, "op": "=", "value": "City 1"}]}


@pytest.mark.parametrize("raw", [
    plan(joins=JOIN, columns=[CITY], aggregations=[agg("avg", alias="mean")], group_by=[CITY]),  # not additive
    GROUPED_TERM, FILTERED_TERM,                                                               # decision (b)
])
def test_where_reconciliation_does_not_apply_it_is_not_required(dataset, raw) -> None:
    from app.pipeline.risk import classify

    dataset("clean")
    validated, _, tables = prepare(raw)
    [entry] = [c for c in classify(validated, tables=tables).checks if c.check == "reconciliation"]
    assert not entry.applicable and not entry.mandatory
    outcome = run(raw, "reconciliation")
    assert outcome.outcome == "passed" and outcome.detail.startswith("Not applicable")


@pytest.mark.parametrize("raw", [SUM_BY_CITY, COUNT_BY_SEGMENT, SUM_JOINED, SUM_ALONE, TERM, GROUPED_TERM,
                                 FILTERED_TERM, TERM_AND_AVERAGE, FILTERED_BY_CITY, BY_CATEGORY,
                                 plan(joins=JOIN, aggregations=[agg("max", alias="m")])])
def test_the_registry_and_the_check_agree_on_where_reconciliation_applies(dataset, raw) -> None:
    from app.pipeline.risk import classify

    dataset("clean")
    validated, _, tables = prepare(raw)
    [entry] = [c for c in classify(validated, tables=tables).checks if c.check == "reconciliation"]
    outcome = run(raw, "reconciliation")
    assert entry.applicable == (not (outcome.detail or "").startswith("Not applicable"))


def test_reconciliation_is_unavailable_when_its_helper_fails(dataset, monkeypatch) -> None:
    dataset("clean")
    validated, compiled, tables = prepare(SUM_BY_CITY)
    result = run_select(compiled.sql)
    broken_helper(monkeypatch)
    [outcome] = run_high_checks(validated, compiled, result, tables, ["reconciliation"], None, CONFIG)
    assert outcome.outcome == "unavailable"
    assert outcome.detail == "The independent totals could not be computed (QueryDatabaseError)."


def test_a_term_next_to_another_measure_is_still_recounted(dataset) -> None:
    from app.pipeline.risk import classify

    dataset("clean")
    validated, _, tables = prepare(TERM_AND_AVERAGE)
    [entry] = [c for c in classify(validated, tables=tables).checks if c.check == "reconciliation"]
    assert entry.applicable
    assert (run(TERM_AND_AVERAGE, "reconciliation").outcome, run(TERM_AND_AVERAGE, "reconciliation").detail) == (
        "passed", None)
    wrong = run(TERM_AND_AVERAGE, "reconciliation", result=fake(["active", "mean"], [(0, 1.0)]))
    assert wrong.outcome == "failed" and "'active customer'" in wrong.detail


def test_a_term_over_more_than_one_join_cannot_be_recounted(dataset, monkeypatch) -> None:
    # The sample declares one join; two joins are simulated on the parsed answer query.
    dataset("clean")
    validated, compiled, tables = prepare(TERM)
    result = run_select(compiled.sql)
    real = high._Context

    class TwoJoins(real):
        def __init__(self, *args):
            super().__init__(*args)
            joins = self.tree.args["joins"]
            self.tree.set("joins", [*joins, joins[0].copy()])

    monkeypatch.setattr(high, "_Context", TwoJoins)
    [outcome] = run_high_checks(validated, compiled, result, tables, ["reconciliation"], None, CONFIG)
    assert (outcome.outcome, outcome.detail) == (
        "unavailable", "The totals of this plan cannot be recounted independently.")


def test_each_reconciliation_part_can_be_turned_off(dataset, execution_spy) -> None:
    dataset("fanout")
    # Group totals off: the join total still runs and sees the fan-out.
    assert run(SUM_BY_CITY, "reconciliation", config=config(reconciliation__group_totals=False)).outcome == "failed"
    # Every part that applies is off: a required recount that is turned off is not a pass.
    off = config(reconciliation__group_totals=False, reconciliation__join_totals=False)
    outcome = run(SUM_JOINED, "reconciliation", config=off)
    assert (outcome.outcome, outcome.detail) == ("unavailable", "The check is turned off in the configuration.")


def test_an_error_while_preparing_the_checks_makes_each_unavailable(dataset, monkeypatch) -> None:
    dataset("clean")
    validated, compiled, tables = prepare(SUM_BY_CITY)
    result = run_select(compiled.sql)

    def broken(*args, **kwargs):
        raise ValueError("unexpected")

    monkeypatch.setattr(high, "_Context", broken)
    outcomes = run_high_checks(validated, compiled, result, tables, list(HIGH_CHECKS), None, CONFIG)
    assert [(o.check, o.outcome) for o in outcomes] == [(name, "unavailable") for name in HIGH_CHECKS]


# --- chosen_meaning (plan only) ---------------------------------------------------------------

def test_a_plan_that_uses_the_chosen_meaning_passes(sample, execution_spy) -> None:
    outcome = run(PLAN_BY_CITY, "chosen_meaning", interpretation=BY_CITY)
    assert (outcome.outcome, outcome.detail) == ("passed", None)
    assert not [p for p, _ in execution_spy.statements if p == "helper"]  # no query needed


@pytest.mark.parametrize(("raw", "detail"), [
    (PLAN_BY_SEGMENT, "The plan does not use the meaning you chose: its grouping differs."),
    ({**PLAN_BY_CITY, "aggregations": [agg("avg", alias="total amount")]},
     "The plan does not use the meaning you chose: its measure differs."),
    ({**PLAN_BY_CITY, "filters": []}, "The plan does not use the meaning you chose: its time period differs."),
    ({**PLAN_BY_SEGMENT, "filters": []},
     "The plan does not use the meaning you chose: its grouping, its time period differ."),
])
def test_a_plan_that_drifts_from_the_chosen_meaning_fails(sample, raw, detail) -> None:
    outcome = run(raw, "chosen_meaning", interpretation=BY_CITY)
    assert (outcome.outcome, outcome.detail) == ("failed", detail)


def test_chosen_meaning_does_not_apply_without_a_choice(sample) -> None:
    outcome = run(PLAN_BY_CITY, "chosen_meaning")
    assert outcome.outcome == "passed" and outcome.detail.startswith("Not applicable")


# --- messages hold no row values or counts (H4) -------------------------------------------------

@pytest.mark.parametrize("name", ["fanout", "orphan", "blank"])
def test_no_detail_holds_row_values_or_counts(dataset, name) -> None:
    dataset(name)
    for raw in (SUM_BY_CITY, SUM_JOINED, TERM):
        validated, compiled, tables = prepare(raw)
        for outcome in run_high_checks(validated, compiled, run_select(compiled.sql), tables, list(HIGH_CHECKS),
                                       None, CONFIG):
            assert no_digits_or_values(outcome.detail), outcome


# --- in the pipeline (US-11, RC-23, H5, H6, H10) ----------------------------------------------

def events(question_id: str, kind: str = "check_result") -> list:
    return [s.event for s in AuditStore().read(question_id) if s.event.event_type == kind]


def test_a_high_plan_runs_its_mandatory_checks_before_release(dataset, execution_spy) -> None:
    dataset("clean")
    mock = MockProvider([CLEAR, SUM_BY_CITY])
    outcome = run_question("q-high", "Total amount by city?", mock, today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 1
    checks = events("q-high")
    high_events = {e.check: e for e in checks if e.config_version == "high-checks-v1"}
    [risk] = events("q-high", "risk_classification")
    mandatory = {c["check"] for c in risk.checks if c["mandatory"] and c["implemented"]}
    assert risk.risk_class == "high" and risk.registry_version == "check-registry-v3"
    assert set(high_events) == mandatory & set(HIGH_CHECKS) == {"join_cardinality", "reconciliation"}
    assert all(e.outcome == "passed" for e in high_events.values())
    # Every mandatory check ran before the answer (US-11): all built mandatory checks are audited.
    assert mandatory - {"schema_validation", "read_only_safety", "execution_limits"} <= {e.check for e in checks}
    # Helper SELECTs went through the executor's gate; one answer SELECT; no extra attempt (RC-23).
    purposes = [p for p, _ in execution_spy.statements]
    assert purposes[0] == "answer" and purposes.count("answer") == 1 and purposes.count("helper") >= 4
    assert len(mock.calls) == 2  # helper SELECTs are not model-written and use no planning attempt


def test_a_failed_join_cardinality_check_blocks_the_answer_and_triggers_correction(dataset) -> None:
    dataset("latent")
    mock = MockProvider([CLEAR, SUM_BY_CITY, SUM_ALONE])
    outcome = run_question("q-card", "Total amount?", mock, today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 2
    first = {e.check: e.outcome for e in events("q-card") if e.attempt == 1}
    # The rows of this answer do not repeat, so only the key check sees the many-to-many join.
    assert first["join_cardinality"] == "failed" and first["row_multiplication"] == "passed"
    # The planner was told which check failed, with names only (H4).
    retry = mock.calls[2].prompt
    assert "join_cardinality" in retry and no_digits_or_values(retry[retry.index("join_cardinality"):][:200])


def test_correction_is_bounded_to_three_attempts(dataset) -> None:
    dataset("latent")
    mock = MockProvider([CLEAR] + [SUM_BY_CITY] * 3)
    outcome = run_question("q-card-3", "Total amount by city?", mock, today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "checks"
    assert outcome.failure.message == REASONS["checks"] and not re.search(r"\d", outcome.failure.message)
    assert outcome.attempts == 3 and len(mock.calls) == 4  # H6: at most 3 attempts
    assert [e.outcome for e in events("q-card-3") if e.check == "join_cardinality"] == ["failed"] * 3


def test_a_failed_reconciliation_is_a_correction_signal(dataset) -> None:
    dataset("fanout")
    mock = MockProvider([CLEAR, SUM_JOINED, SUM_ALONE])
    outcome = run_question("q-recon", "Total amount?", mock, today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 2
    first = {e.check: e.outcome for e in events("q-recon") if e.attempt == 1}
    assert first["reconciliation"] == "failed"


def test_warnings_do_not_block_the_answer(dataset) -> None:
    dataset("orphan")
    outcome = run_question("q-warn", "Total amount?", MockProvider([CLEAR, SUM_JOINED]), today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 1
    outcomes = {e.check: e.outcome for e in events("q-warn")}
    assert outcomes["join_cardinality"] == "warning" and outcomes["reconciliation"] == "warning"


def test_an_unavailable_mandatory_high_check_is_honest_failure(dataset, monkeypatch) -> None:
    dataset("clean")
    broken_helper(monkeypatch)
    mock = MockProvider([CLEAR, SUM_BY_CITY])
    outcome = run_question("q-unavail-h", "Total amount by city?", mock, today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "checks_unavailable"
    assert outcome.failure.message == REASONS["checks_unavailable"] and not re.search(r"\d", outcome.failure.message)
    assert outcome.attempts == 1 and len(mock.calls) == 2  # not a correction signal: no retry
    unavailable = {e.check for e in events("q-unavail-h") if e.outcome == "unavailable"}
    assert unavailable == {"join_cardinality", "reconciliation"}
    [error] = events("q-unavail-h", "error")[-1:]
    assert error.message.startswith("Mandatory checks could not run: join_cardinality")


def test_a_mandatory_high_check_turned_off_in_its_configuration_is_honest_failure(dataset, monkeypatch) -> None:
    dataset("clean")
    off = config(join_cardinality__enabled=False)
    monkeypatch.setattr(high, "load_config", lambda path=None: off)
    mock = MockProvider([CLEAR, SUM_BY_CITY])
    outcome = run_question("q-off-h", "Total amount by city?", mock, today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "checks_unavailable"
    assert outcome.attempts == 1 and len(mock.calls) == 2
    [event] = [e for e in events("q-off-h") if e.check == "join_cardinality"]
    assert (event.outcome, event.detail) == ("unavailable", "The check is turned off in the configuration.")


def test_a_plan_that_drifts_from_the_chosen_meaning_is_corrected(sample) -> None:
    mock = MockProvider([AMBIGUOUS_SAMPLE, PLAN_BY_SEGMENT, PLAN_BY_CITY])
    first = run_question("q-drift", QUESTION, mock, today=TODAY)
    outcome = continue_question("q-drift", QUESTION, first.clarification, 1, mock, today=TODAY)  # "by city"
    assert outcome.answer is not None and outcome.attempts == 2
    drift = [e for e in events("q-drift") if e.check == "chosen_meaning"]
    assert [(e.attempt, e.outcome) for e in drift] == [(1, "failed"), (2, "passed")]


def test_a_low_or_medium_plan_does_not_run_the_high_checks(dataset) -> None:
    dataset("clean")
    run_question("q-not-high", "Total by category?", MockProvider([CLEAR, plan(
        columns=[col("orders", "category")], aggregations=[agg("sum", alias="total")],
        group_by=[col("orders", "category")])]), today=TODAY)
    assert not [e for e in events("q-not-high") if e.config_version == "high-checks-v1"]


def test_an_error_inside_a_high_check_is_its_unavailable_outcome(dataset, monkeypatch) -> None:
    dataset("clean")

    def broken(ctx):
        raise ValueError("unexpected")

    monkeypatch.setitem(high.HIGH_CHECKS, "chosen_meaning", broken)
    outcome = run(PLAN_BY_CITY, "chosen_meaning", interpretation=BY_CITY)
    assert (outcome.outcome, outcome.detail) == ("unavailable", "The check could not run (ValueError).")


def test_high_checks_call_no_model() -> None:
    tree = ast.parse(Path(high.__file__).read_text(encoding="utf-8"))
    modules = {n.module for n in ast.walk(tree) if isinstance(n, (ast.ImportFrom,)) and n.module}
    assert not any(m.startswith(("app.llm", "app.pipeline.planner", "app.pipeline.ambiguity")) for m in modules)
    assert question.HIGH_RESULT_CHECKS is run_high_checks
