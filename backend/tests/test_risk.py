"""Issue #31 (TMP-22): the deterministic risk classifier and check registry (US-11, RC-18, DD-09; H1, H6, H10).

Fixed plan fixtures for every RC-18 rule and for the highest-class-wins case, the versioned
registry and its applicability, and the audit record: one ``risk_classification`` per validated
plan, so every corrected plan is classified again. Owner decisions on #31: the classification
is a new audit event (ADR 0004), and checks that #32 and #33 will build are listed as planned.
Every pipeline test uses the mock provider (AR-11).
"""

from __future__ import annotations

import ast
import datetime as dt
from pathlib import Path

import pytest

from app.audit.events import AuditStore, RiskClassificationEvent
from app.llm.mock import MockProvider
from app.pipeline import question, risk
from app.pipeline.checks import CheckOutcome, run_base_checks
from app.pipeline.ir import parse_plan
from app.pipeline.question import continue_question, run_question
from app.pipeline.risk import (
    CHECK_REGISTRY_VERSION,
    REGISTRY,
    RISK_POLICY_VERSION,
    classify,
)
from app.pipeline.schema_profile import ColumnProfile, TableProfile
from app.pipeline.validator import validate_plan
from app.semantic.loader import ActiveSemanticLayer, load_section

REPO_LAYER = Path(__file__).resolve().parents[2] / "semantic_layer.yaml"
TODAY = dt.date(2026, 12, 10)

TABLES = [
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
SCHEMA = {t.name: {c.name: c.type for c in t.columns} for t in TABLES}

AMOUNT = {"table": "orders", "column": "amount"}
ORDER_DATE = {"table": "orders", "column": "order_date"}
CATEGORY = {"table": "orders", "column": "category"}
STATUS = {"table": "orders", "column": "status"}
CITY = {"table": "customers", "column": "city"}
SHIPPED = {"kind": "compare", "column": STATUS, "op": "=", "value": "shipped"}
LAST_90 = {"kind": "relative_date", "column": ORDER_DATE, "last": 90, "unit": "day"}
IN_2025 = {"kind": "between", "column": ORDER_DATE, "low": "2025-01-01", "high": "2025-12-31"}
CLEAR = {"ambiguous": False, "alternatives": []}


def _meaning(table: str, column: str) -> dict:
    return {"source_table": "orders", "joins": ["orders_to_customers"] if table == "customers" else [],
            "measure": {"kind": "aggregate", "function": "sum", "column": AMOUNT, "alias": "total amount"},
            "group_by": [{"table": table, "column": column}], "time_period": None}


# Two meanings of "by place": the customer's city, or the order's category (a stand-in).
AMBIGUOUS = {"ambiguous": True, "alternatives": [_meaning("customers", "city"), _meaning("orders", "category")]}


def agg(function: str, column: dict | None = AMOUNT, alias: str = "value") -> dict:
    measure = {"kind": "aggregate", "function": function, "alias": alias}
    if column is not None:
        measure["column"] = column
    return measure


def plan(**parts) -> dict:
    base = {"ir_version": 1, "source_table": "orders"}
    base.update(parts)
    return base


@pytest.fixture
def layer() -> ActiveSemanticLayer:
    """The repository's semantic layer, sample section (one join, one term)."""
    return load_section("sample", SCHEMA, REPO_LAYER)


@pytest.fixture
def metric_layer(tmp_path: Path) -> ActiveSemanticLayer:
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
    return load_section("sample", SCHEMA, path)


def assess(raw: dict, layer: ActiveSemanticLayer, **options):
    return classify(validate_plan(raw, TABLES, layer), tables=TABLES, **options)


def rules(assessment) -> list[str]:
    return [r.rule for r in assessment.rules]


def check(assessment, name: str):
    return next(c for c in assessment.checks if c.check == name)


# --- RC-18: one fixture per rule ------------------------------------------------------------

FIXTURES = {
    # Low: single-table projection, filter or count.
    "projection": (plan(columns=[CATEGORY, AMOUNT]), "low", ["single_table_projection"]),
    "filter": (plan(columns=[AMOUNT], filters=[SHIPPED, IN_2025]), "low", ["single_table_projection"]),
    "row count": (plan(aggregations=[agg("count", None)]), "low", ["single_table_count"]),
    "filtered count of a column": (plan(aggregations=[agg("count", AMOUNT)], filters=[LAST_90]), "low",
                                   ["single_table_count"]),
    # Medium: other aggregation, grouping, sorting, top-N, time bucketing.
    "sum": (plan(aggregations=[agg("sum")]), "medium", ["aggregation"]),
    "count distinct": (plan(aggregations=[agg("count_distinct", CATEGORY)]), "medium", ["aggregation"]),
    "grouping": (plan(columns=[CATEGORY], aggregations=[agg("count", None)], group_by=[CATEGORY]),
                 "medium", ["grouping"]),
    "sorting": (plan(columns=[AMOUNT], order_by=[{"column": AMOUNT, "direction": "desc"}]), "medium", ["sorting"]),
    "top-N": (plan(columns=[AMOUNT], limit=5), "medium", ["top_n"]),
    "time bucketing": (plan(aggregations=[agg("count", None)],
                            time_bucket={"column": ORDER_DATE, "unit": "month", "alias": "month"}),
                       "medium", ["time_bucketing"]),
    "sum by category, top 3": (plan(columns=[CATEGORY], aggregations=[agg("sum", alias="total")],
                                    group_by=[CATEGORY], order_by=[{"alias": "total", "direction": "desc"}],
                                    limit=3),
                               "medium", ["aggregation", "grouping", "sorting", "top_n"]),
    # High: declared join, multiple derived transformations, clarification (tested below).
    "declared join": (plan(columns=[CITY, AMOUNT], joins=["orders_to_customers"]), "high", ["declared_join"]),
    "term (brings in its join)": (plan(aggregations=[{"kind": "term", "name": "active customer",
                                                      "alias": "active"}]),
                                  "high", ["declared_join", "aggregation"]),
    "two derived measures": (plan(aggregations=[agg("sum", alias="total"), agg("avg", alias="average")]),
                             "high", ["derived_transformations", "aggregation"]),
    # Owner decision on #31: only measures count, so one measure per time bucket stays Medium.
    "a sum per month": (plan(aggregations=[agg("sum")],
                             time_bucket={"column": ORDER_DATE, "unit": "month", "alias": "month"}),
                        "medium", ["aggregation", "time_bucketing"]),
    "two sums per month": (plan(aggregations=[agg("sum", alias="a"), agg("max", alias="b")],
                                time_bucket={"column": ORDER_DATE, "unit": "month", "alias": "month"}),
                           "high", ["derived_transformations", "aggregation", "time_bucketing"]),
}


@pytest.mark.parametrize("name", FIXTURES)
def test_fixed_plans_get_the_exact_rc18_class(name: str, layer) -> None:
    raw, expected, expected_rules = FIXTURES[name]
    assessment = assess(raw, layer)
    assert assessment.risk_class == expected
    assert rules(assessment) == expected_rules


def test_the_highest_applicable_class_wins(layer) -> None:
    # A join (High) with a sum, grouping and sorting (Medium): High, and every rule is recorded.
    assessment = assess(plan(columns=[CITY], joins=["orders_to_customers"], aggregations=[agg("sum", alias="t")],
                             group_by=[CITY], order_by=[{"alias": "t", "direction": "desc"}]), layer)
    assert assessment.risk_class == "high"
    assert {r.risk_class for r in assessment.rules} == {"high", "medium"}
    assert rules(assessment) == ["declared_join", "aggregation", "grouping", "sorting"]


def test_a_question_that_required_clarification_is_high(layer) -> None:
    low = plan(columns=[AMOUNT])
    assert assess(low, layer).risk_class == "low"
    clarified = assess(low, layer, clarified=True)
    assert clarified.risk_class == "high"
    assert rules(clarified) == ["clarification"]


def test_metrics_follow_their_aggregation(metric_layer) -> None:
    count = assess(plan(aggregations=[{"kind": "metric", "name": "order count", "alias": "n"}]), metric_layer)
    total = assess(plan(aggregations=[{"kind": "metric", "name": "total order amount", "alias": "t"}]),
                   metric_layer)
    assert (count.risk_class, rules(count)) == ("low", ["single_table_count"])
    assert (total.risk_class, rules(total)) == ("medium", ["aggregation"])


def test_only_a_validated_plan_is_classified(layer) -> None:
    # Unsupported operations are rejected regardless of risk: an unchecked plan gets no class.
    for unchecked in (plan(columns=[AMOUNT]), parse_plan(plan(columns=[AMOUNT]))):
        with pytest.raises(TypeError, match="Only a ValidatedPlan"):
            classify(unchecked)


# --- the versioned registry -----------------------------------------------------------------

def test_the_registry_is_versioned_and_lists_every_rc18_check() -> None:
    assert RISK_POLICY_VERSION == "risk-policy-v1" and CHECK_REGISTRY_VERSION == "check-registry-v3"
    by_name = {e.check: e for e in REGISTRY}
    assert len(by_name) == len(REGISTRY)  # one entry per check
    every = {"schema_validation", "read_only_safety", "execution_limits", "empty_result",
             "impossible_percentage", "row_multiplication"}
    medium = {"aggregate_type", "null_handling", "grouping_grain", "date_boundary"}
    high = {"join_cardinality", "reconciliation", "chosen_meaning"}
    assert set(by_name) == every | medium | high
    assert all(by_name[c].classes == {"low", "medium", "high"} and by_name[c].implemented for c in every)
    assert all(by_name[c].classes == {"medium", "high"} for c in medium)
    assert all(by_name[c].classes == {"high"} for c in high)
    # The Medium checks are built (#32), and so are the High ones (#33).
    assert all(by_name[c].implemented and by_name[c].planned_in is None for c in medium | high)


def test_a_low_plan_needs_only_the_checks_every_class_needs(layer) -> None:
    assessment = assess(plan(aggregations=[agg("count", None)]), layer)
    assert assessment.mandatory_checks == ("schema_validation", "read_only_safety", "execution_limits",
                                           "empty_result")
    # aggregate_type applies to a count, but it is not mandatory for a Low plan.
    assert check(assessment, "aggregate_type").applicable and not check(assessment, "aggregate_type").mandatory


def test_a_medium_plan_adds_its_applicable_checks(layer) -> None:
    assessment = assess(plan(columns=[CATEGORY], aggregations=[agg("sum", alias="t")], group_by=[CATEGORY]),
                        layer)
    assert assessment.risk_class == "medium"
    assert set(assessment.mandatory_checks) >= {"aggregate_type", "null_handling", "grouping_grain"}
    assert not check(assessment, "date_boundary").applicable
    assert not check(assessment, "join_cardinality").mandatory and not check(assessment, "reconciliation").mandatory


@pytest.mark.parametrize("period", [LAST_90, IN_2025], ids=["relative date", "date range on a DATE column"])
def test_date_boundaries_apply_to_date_ranges(period, layer) -> None:
    assessment = assess(plan(aggregations=[agg("sum")], filters=[period]), layer)
    assert check(assessment, "date_boundary").applicable and check(assessment, "date_boundary").mandatory


def test_a_filter_on_a_text_column_is_not_a_date_range(layer) -> None:
    assessment = assess(plan(aggregations=[agg("sum")], filters=[SHIPPED]), layer)
    assert not check(assessment, "date_boundary").applicable


def test_a_high_join_plan_needs_its_join_checks(layer) -> None:
    assessment = assess(plan(columns=[CITY], joins=["orders_to_customers"], aggregations=[agg("sum", alias="t")],
                             group_by=[CITY]), layer)
    mandatory = set(assessment.mandatory_checks)
    assert {"row_multiplication", "join_cardinality", "reconciliation"} <= mandatory
    assert check(assessment, "join_cardinality").implemented and check(assessment, "reconciliation").implemented
    # No meaning was chosen, so chosen_meaning does not apply.
    assert not check(assessment, "chosen_meaning").applicable


def test_a_percentage_column_makes_the_percentage_check_apply() -> None:
    tables = [TableProfile("scores", 2, [ColumnProfile("team", "VARCHAR"), ColumnProfile("win %", "DOUBLE")])]
    layer = load_section("scores.csv", {"scores": {"team": "VARCHAR", "win %": "DOUBLE"}}, REPO_LAYER)
    validated = validate_plan({"ir_version": 1, "source_table": "scores",
                               "aggregations": [agg("avg", {"table": "scores", "column": "win %"})]},
                              tables, layer)
    assessment = classify(validated, tables=tables)
    assert check(assessment, "impossible_percentage").mandatory


# --- the audit record (H10) -------------------------------------------------------------------

def risk_events(question_id: str) -> list:
    return [s.event for s in AuditStore().read(question_id) if s.event.event_type == "risk_classification"]


@pytest.fixture
def sample():
    from app.pipeline import loader

    loader.load_sample()


def test_the_class_policy_version_and_checks_are_logged(sample) -> None:
    raw = plan(columns=[CATEGORY], aggregations=[agg("sum", alias="t")], group_by=[CATEGORY])
    outcome = run_question("q-risk", "Total amount by category?", MockProvider([CLEAR, raw]), today=TODAY)
    assert outcome.answer is not None
    [event] = risk_events("q-risk")
    assert isinstance(event, RiskClassificationEvent) and event.attempt == 1
    assert event.risk_class == "medium"
    assert event.policy_version == RISK_POLICY_VERSION and event.registry_version == CHECK_REGISTRY_VERSION
    assert [r["rule"] for r in event.rules] == ["aggregation", "grouping"]
    logged = {c["check"]: c for c in event.checks}
    assert set(logged) == {e.check for e in REGISTRY}
    assert logged["grouping_grain"] == {"check": "grouping_grain", "applicable": True, "mandatory": True,
                                       "implemented": True, "detail": "Applies: the plan groups rows.",
                                       "planned_in": None}
    # Logged before the query is compiled, after validation.
    types = [s.event.event_type for s in AuditStore().read("q-risk")]
    assert types.index("plan_attempt") < types.index("risk_classification") < types.index("compiled_query")


def test_the_logged_classification_holds_no_row_values(sample) -> None:
    raw = plan(columns=[AMOUNT], filters=[SHIPPED])
    run_question("q-risk-h4", "Shipped amounts?", MockProvider([CLEAR, raw]), today=TODAY)
    [event] = risk_events("q-risk-h4")
    assert "shipped" not in event.model_dump_json().casefold()


def test_each_corrected_plan_is_reclassified(sample, monkeypatch) -> None:
    # Attempt 1 (Medium) fails a result check, a concrete signal (H6); attempt 2 (Low) passes.
    calls = []

    def checks(validated, compiled, result):
        calls.append(1)
        outcomes = run_base_checks(validated, compiled, result)
        if len(calls) == 1:
            return [CheckOutcome("empty_result", "failed", "forced for the test", "base-checks-v1")]
        return outcomes

    monkeypatch.setattr(question, "RESULT_CHECKS", checks)
    medium = plan(columns=[CATEGORY], aggregations=[agg("sum", alias="t")], group_by=[CATEGORY])
    low = plan(aggregations=[agg("count", None)])
    outcome = run_question("q-risk-2", "Orders?", MockProvider([CLEAR, medium, low]), today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 2
    assert [(e.attempt, e.risk_class) for e in risk_events("q-risk-2")] == [(1, "medium"), (2, "low")]


def test_a_plan_that_fails_validation_gets_no_class(sample, execution_spy) -> None:
    # Unsupported operations are rejected regardless of risk: three plans with an unknown field.
    unsupported = plan(columns=[AMOUNT], window={"over": "category"})
    outcome = run_question("q-risk-x", "Running total?", MockProvider([CLEAR] + [unsupported] * 3), today=TODAY)
    assert outcome.failure is not None and outcome.failure.reason == "plan_invalid"
    assert risk_events("q-risk-x") == []
    execution_spy.assert_nothing_ran()


def test_a_plan_that_would_be_high_but_fails_validation_gets_no_class(sample, execution_spy) -> None:
    # An undeclared join with a sum would be High if accepted; the validator rejects it first.
    undeclared = plan(columns=[CATEGORY], joins=["not_declared"], aggregations=[agg("sum", alias="t")],
                      group_by=[CATEGORY])
    outcome = run_question("q-risk-y", "Total by category?", MockProvider([CLEAR] + [undeclared] * 3), today=TODAY)
    assert outcome.failure is not None and outcome.failure.reason in ("plan_rejected", "missing_data")
    assert risk_events("q-risk-y") == []
    execution_spy.assert_nothing_ran()


def test_a_chosen_meaning_is_classified_high(sample) -> None:
    # Medium on its own (one table, grouped); High because a meaning was chosen. The plan uses the
    # chosen meaning, "by category", or the High check chosen_meaning (#33) would refuse it.
    by_category = plan(aggregations=[agg("sum", alias="total amount")], group_by=[CATEGORY])
    mock = MockProvider([AMBIGUOUS, by_category])
    first = run_question("q-risk-c", "Total amount by place?", mock, today=TODAY)
    outcome = continue_question("q-risk-c", "Total amount by place?", first.clarification, 2, mock, today=TODAY)
    assert outcome.answer is not None
    [event] = risk_events("q-risk-c")
    assert event.risk_class == "high" and event.rules[0]["rule"] == "clarification"


# --- no model (H1) --------------------------------------------------------------------------

def test_the_classifier_imports_no_model_code() -> None:
    tree = ast.parse(Path(risk.__file__).read_text(encoding="utf-8"))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any(m.startswith(("app.llm", "app.pipeline.planner", "app.pipeline.ambiguity")) for m in imported)
    assert not any(m.split(".")[0] in {"anthropic", "google", "openai"} for m in imported)
