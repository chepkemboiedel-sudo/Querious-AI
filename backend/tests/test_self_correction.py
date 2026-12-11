"""Issue #10 (TMP-19): bounded self-correction with exact error feedback.

US-06, RC-04, DD-05, RC-03, RC-22; H4, H5, H6, H10; AR-3, AR-5, AR-11. Every test uses the
scripted mock provider: no network.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

import pytest

from app.audit.events import AuditStore
from app.llm.mock import MockProvider
from app.llm.provider import ProviderError
from app.pipeline import loader, question
from app.pipeline.executor import QueryDatabaseError, QueryTimeoutError
from app.pipeline.ir import plan_json_schema
from app.pipeline.question import MAX_ATTEMPTS, REASONS, run_question

FIXTURES = Path(__file__).parent / "fixtures"
PLAN = json.loads((FIXTURES / "planner" / "valid_active_customers_by_city.json").read_text(encoding="utf-8"))
MALFORMED = json.loads((FIXTURES / "planner" / "malformed_plan.json").read_text(encoding="utf-8"))
# Passes the IR schema, but names a column the dataset does not have: the validator rejects it.
UNKNOWN_COLUMN = {**PLAN, "columns": [{"table": "customers", "column": "region"}],
                  "group_by": [{"table": "customers", "column": "region"}]}
# Sums order amounts per city through the join: a valid plan whose result passes the checks.
SUM_BY_CITY = {"ir_version": 1, "source_table": "orders", "joins": ["orders_to_customers"],
               "aggregations": [{"kind": "aggregate", "function": "sum",
                                 "column": {"table": "orders", "column": "amount"}, "alias": "total"}],
               "group_by": [{"table": "customers", "column": "city"}]}
# Counts customers through the join, so customer rows repeat: the row-multiplication check fails.
FANOUT = {"ir_version": 1, "source_table": "customers", "joins": ["orders_to_customers"],
          "aggregations": [{"kind": "aggregate", "function": "count",
                            "column": {"table": "customers", "column": "customer_id"}, "alias": "customers"}],
          "group_by": [{"table": "customers", "column": "segment"}]}
EMPTY_PLAN = {"ir_version": 1, "source_table": "orders",
              "aggregations": [{"kind": "aggregate", "function": "sum",
                                "column": {"table": "orders", "column": "amount"}, "alias": "total"}],
              "filters": [{"kind": "compare", "column": {"table": "orders", "column": "status"},
                           "op": "=", "value": "no such status"}]}
CLEAR = {"ambiguous": False, "alternatives": []}
TODAY = dt.date(2026, 12, 10)
# A DuckDB error that quotes a cell value and a number from the data (AC: literals removed).
CELL_ERROR = QueryDatabaseError(
    "ConversionException", "Conversion Error: Could not convert string 'Westbrook' to INT32 at row 4711")


@pytest.fixture
def sample() -> None:
    loader.load_sample()


def events(question_id: str):
    return [s.event for s in AuditStore().read(question_id)]


def planner_prompts(mock: MockProvider) -> list[str]:
    """The planner calls, in order (the first call is always the ambiguity check)."""
    return [c.prompt for c in mock.calls if c.schema == plan_json_schema()]


def previous_error(prompt: str):
    context = json.loads(prompt[prompt.index("{"):])
    return context.get("previous_error")


def fail_first_queries(monkeypatch, *errors: Exception) -> list[str]:
    """Make the first answer queries raise ``errors``; later ones run for real. Returns the SQL seen."""
    real, seen, pending = question.run_select, [], list(errors)

    def run(sql, **kwargs):
        seen.append(sql)
        if pending:
            raise pending.pop(0)
        return real(sql, **kwargs)

    monkeypatch.setattr(question, "run_select", run)
    return seen


# --- H6 (required): the loop stops after 3 attempts and logs each ---------------------------

def test_required_h6_the_loop_stops_after_three_attempts_and_logs_each(sample, monkeypatch) -> None:
    # Three different signals, one per attempt: an IR schema error, a validator rejection and
    # a database error. A fourth plan is scripted but must never be asked for.
    fail_first_queries(monkeypatch, CELL_ERROR)
    mock = MockProvider([CLEAR, MALFORMED, UNKNOWN_COLUMN, PLAN, PLAN])
    outcome = run_question("q-h6", "Which cities?", mock, today=TODAY)

    assert MAX_ATTEMPTS == 3
    assert len(planner_prompts(mock)) == 3 and len(mock.calls) == 4  # never a fourth attempt
    assert outcome.answer is None and outcome.failure.reason == "query"
    assert outcome.failure.attempts == outcome.attempts == 3
    assert outcome.failure.message == REASONS["query"]

    logged = events("q-h6")
    plans = [e for e in logged if e.event_type == "plan_attempt"]
    errors = [e for e in logged if e.event_type == "error"]
    assert [p.attempt for p in plans] == [1, 2, 3]
    assert plans[0].plan is None and plans[1].plan is not None and plans[2].plan is not None
    assert [(e.attempt, e.stage) for e in errors] == [(1, "planning"), (2, "checking"), (3, "running")]
    # The attempt that ran has its compiled query logged under its own attempt number.
    assert [e.attempt for e in logged if e.event_type == "compiled_query"] == [3]


def test_three_failed_checks_log_each_attempts_checks_and_release_nothing(sample) -> None:
    mock = MockProvider([CLEAR] + [FANOUT] * 3)
    outcome = run_question("q-checks", "How many customers per segment?", mock, today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "checks" and outcome.failure.attempts == 3
    checks = [e for e in events("q-checks") if e.event_type == "check_result"]
    assert sorted({e.attempt for e in checks}) == [1, 2, 3]
    base = {"empty_result", "impossible_percentage", "row_multiplication"}
    assert all(len([e for e in checks if e.attempt == n and e.check in base]) == 3 for n in (1, 2, 3))
    assert [e.attempt for e in events("q-checks") if e.event_type == "execution"] == [1, 2, 3]


# --- US-06: an injected first-attempt schema failure is recovered ---------------------------

def test_us06_a_first_attempt_schema_failure_is_recovered(sample) -> None:
    mock = MockProvider([CLEAR, MALFORMED, PLAN])
    outcome = run_question("q-us06", "Which cities have the most active customers?", mock, today=TODAY)
    assert outcome.failure is None and outcome.answer.status == "answered"
    assert outcome.attempts == 2 and len(planner_prompts(mock)) == 2
    # The retry carries the IR's specific issues: field names and problems.
    feedback = previous_error(planner_prompts(mock)[1])
    assert isinstance(feedback, list) and feedback
    assert {"field", "problem"} <= set(feedback[0])
    assert any("aggregations" in item["field"] or "limit" in item["field"] for item in feedback)
    assert previous_error(planner_prompts(mock)[0]) is None


# --- each retry includes the specific error ---------------------------------------------------

def test_a_validator_rejection_is_sent_back_as_its_issues_and_the_correction_is_revalidated(
        sample, execution_spy) -> None:
    from app.pipeline.validator import PlanValidationError, validate_plan

    mock = MockProvider([CLEAR, UNKNOWN_COLUMN, UNKNOWN_COLUMN, PLAN])
    outcome = run_question("q-val", "Which cities?", mock, today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 3

    with pytest.raises(PlanValidationError) as rejected:
        validate_plan(UNKNOWN_COLUMN, loader.active_dataset().tables, loader.active_semantic_layer())
    prompts = planner_prompts(mock)
    assert previous_error(prompts[1]) == rejected.value.for_planner()
    assert previous_error(prompts[2]) == rejected.value.for_planner()  # the corrected plan was rejected again
    # Rejected plans never ran: only the third, valid plan reached the database.
    purposes = [purpose for purpose, _ in execution_spy.statements]
    # One executed answer SELECT; the rest are the checks' own helper SELECTs (RC-23, #32).
    assert purposes.count("answer") == 1 and set(purposes) <= {"answer", "helper"}
    errors = [e for e in events("q-val") if e.event_type == "error"]
    assert [(e.attempt, e.stage) for e in errors] == [(1, "checking"), (2, "checking")]


def test_a_failed_check_is_sent_back_and_only_the_passing_attempt_is_shown(sample) -> None:
    mock = MockProvider([CLEAR, FANOUT, SUM_BY_CITY])
    outcome = run_question("q-fix", "Customers by city?", mock, today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 2
    feedback = previous_error(planner_prompts(mock)[1])
    assert isinstance(feedback, str) and "row_multiplication" in feedback
    # The answer is the second attempt's result, never the first attempt's (failed) one.
    assert outcome.answer.columns == ("city", "total")
    assert "segment" not in outcome.answer.columns


def test_a_database_timeout_is_a_signal_too(sample, monkeypatch) -> None:
    fail_first_queries(monkeypatch, QueryTimeoutError(15))
    mock = MockProvider([CLEAR, PLAN, PLAN])
    outcome = run_question("q-slow", "Which cities?", mock, today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 2
    assert "stopped" in previous_error(planner_prompts(mock)[1])


# --- H4: literal values are removed from database errors; the full error stays local ---------

def test_database_error_values_never_reach_the_model_but_stay_in_the_audit_log(sample, monkeypatch) -> None:
    fail_first_queries(monkeypatch, CELL_ERROR)
    mock = MockProvider([CLEAR, PLAN, PLAN])
    outcome = run_question("q-h4", "Which cities?", mock, today=TODAY)
    assert outcome.answer is not None

    retry = planner_prompts(mock)[1]
    assert "Westbrook" not in retry and "4711" not in retry
    assert previous_error(retry) == ("ConversionException: Conversion Error: Could not convert string "
                                     "<value> to INT32 at row <number>")
    for call in mock.calls:  # no call at all carried the values
        assert "Westbrook" not in call.prompt and "4711" not in call.prompt

    error = next(e for e in events("q-h4") if e.event_type == "error")
    assert error.attempt == 1 and error.stage == "running"
    assert "'Westbrook'" in error.message and "4711" in error.message  # full error kept locally


def test_result_rows_are_never_sent_back(sample) -> None:
    # The first attempt ran and returned rows before its check failed; none of them is sent.
    mock = MockProvider([CLEAR, FANOUT, SUM_BY_CITY])
    run_question("q-rows", "Customers by city?", mock, today=TODAY)
    segments = {row[0] for row in loader_rows("SELECT DISTINCT segment FROM customers")}
    retry = planner_prompts(mock)[1]
    assert segments and not any(f'"{s}"' in retry or f"'{s}'" in retry for s in segments)


def loader_rows(sql: str):
    from app.pipeline.executor import run_helper_select

    return run_helper_select(sql).rows


# --- only concrete signals retry (H6, P-8) -----------------------------------------------------

def test_an_empty_result_does_not_trigger_a_retry(sample) -> None:
    mock = MockProvider([CLEAR, EMPTY_PLAN, PLAN])
    outcome = run_question("q-empty", "Total for no status?", mock, today=TODAY)
    assert outcome.answer.status == "empty" and outcome.attempts == 1
    assert len(planner_prompts(mock)) == 1


def test_an_unavailable_check_does_not_trigger_a_retry(sample, monkeypatch) -> None:
    from app.pipeline.checks import base

    def broken(sql, **kwargs):
        raise QueryDatabaseError("IOException", "x")

    monkeypatch.setattr(base, "run_helper_select", broken)
    mock = MockProvider([CLEAR, SUM_BY_CITY, PLAN])
    outcome = run_question("q-unavail", "Total by city?", mock, today=TODAY)
    # row_multiplication is mandatory for a join: unavailable means honest failure, not a retry
    # (owner decision 5A on #32).
    assert outcome.answer is None and outcome.failure.reason == "checks_unavailable"
    assert outcome.attempts == 1 and len(mock.calls) == 2


def test_a_provider_failure_does_not_trigger_a_retry(sample) -> None:
    mock = MockProvider([CLEAR, MALFORMED, ProviderError("unavailable", "down"), PLAN])
    outcome = run_question("q-down", "Which cities?", mock, today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "service_unavailable"
    assert outcome.attempts == 2 and len(mock.calls) == 3


def test_a_compile_error_does_not_trigger_a_retry(sample, monkeypatch) -> None:
    from app.pipeline.compiler import CompileError

    def refuse(*args, **kwargs):
        raise CompileError("refused")

    monkeypatch.setattr(question, "compile_plan", refuse)
    mock = MockProvider([CLEAR, PLAN, PLAN])
    outcome = run_question("q-compile", "Which cities?", mock, today=TODAY)
    assert outcome.failure.reason == "compile" and outcome.attempts == 1


def test_the_model_is_never_asked_to_judge_its_answer(sample) -> None:
    mock = MockProvider([CLEAR, FANOUT, SUM_BY_CITY])
    run_question("q-judge", "Customers by city?", mock, today=TODAY)
    # Two kinds of call only: the ambiguity check, then planner calls with the IR schema.
    assert [c.schema == plan_json_schema() for c in mock.calls] == [False, True, True]
    for prompt in planner_prompts(mock):
        assert not re.search(r"\b(judge|confiden|correct\?|assess|verify your)", prompt, re.IGNORECASE)


# --- "Attempt n of 3" and the honest failure state ---------------------------------------------

def test_the_current_attempt_number_is_reported(sample) -> None:
    seen: list[int] = []
    mock = MockProvider([CLEAR, MALFORMED, UNKNOWN_COLUMN, PLAN])
    run_question("q-n", "Which cities?", mock, today=TODAY, on_attempt=seen.append)
    assert seen == [1, 2, 3]


def test_a_chosen_meaning_is_kept_on_every_attempt(sample) -> None:
    from app.pipeline.question import continue_question

    ambiguous = {"ambiguous": True, "alternatives": [
        {"source_table": "orders", "joins": ["orders_to_customers"],
         "measure": {"kind": "aggregate", "function": "sum",
                     "column": {"table": "orders", "column": "amount"}, "alias": "total"},
         "group_by": [{"table": "customers", "column": "city"}]},
        {"source_table": "orders", "joins": [],
         "measure": {"kind": "aggregate", "function": "sum",
                     "column": {"table": "orders", "column": "amount"}, "alias": "total"},
         "group_by": [{"table": "orders", "column": "status"}]},
    ]}
    mock = MockProvider([ambiguous, MALFORMED, SUM_BY_CITY])
    first = run_question("q-meaning", "Total by place?", mock, today=TODAY)
    assert first.clarification is not None
    chosen = first.clarification.alternatives[0]
    outcome = continue_question("q-meaning", "Total by place?", first.clarification, chosen.id, mock, today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 2
    prompts = planner_prompts(mock)
    assert all("interpretation" in json.loads(p[p.index("{"):]) for p in prompts)
