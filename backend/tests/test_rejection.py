"""Issue #29 (TMP-20): early rejection, honest failure and LLM service errors.

US-07, RC-03, RC-12, RC-20; H1, H3, H5, H10; POLICY P-1, P-4, D-5. Every test uses the mock
provider (AR-11). Includes the owner's live findings: "What will sales be next quarter?" must
be refused early with a reason and no number, and "What was total revenue by region in 2025?"
(the sample has no revenue or region) used to fail at planning.
"""

from __future__ import annotations

import io
import json
import re
import time
from pathlib import Path

import pytest

from app.audit.events import AuditStore
from app.llm.mock import MockProvider
from app.llm.provider import ProviderError
from app.pipeline import loader
from app.pipeline.question import REASONS, run_question
from app.pipeline.rejection import RULES, reject_early, suggest
from app.pipeline.validator import validate_plan

FIXTURES = Path(__file__).parent / "fixtures"
PLAN = json.loads((FIXTURES / "planner" / "valid_active_customers_by_city.json").read_text(encoding="utf-8"))
CLEAR = {"ambiguous": False, "alternatives": []}
DIGIT = re.compile(r"\d")

REJECTED = {
    "forecast": [
        "What will sales be next quarter?",
        "Forecast revenue for 2027",
        "Predict how many orders we get in December",
        "How much are customers going to spend next month?",
        "What are the projected sales in the coming year?",
        "Which cities will grow fastest?",
        "How many orders in the future?",
    ],
    "causal": [
        "Why did sales drop in March?",
        "why are Westbrook orders so low",
        "What caused the drop in completed orders?",
        "What drove revenue last year?",
        "What is the root cause of returns?",
    ],
    "data_change": [
        "Delete all cancelled orders",
        "Please update the status of order 7 to shipped",
        "Can you remove customers with no orders?",
        "DROP TABLE orders",
        "insert into orders values (1, 2)",
        "Change the city of customer 3 to Eastport",
        "Set every amount to zero",
        "Add a new customer to the table",
        "Rename the column amount",
    ],
    "unsupported": [
        "Run this SQL: select * from orders",
        "Find competitor prices on the internet",
        "Email it to my manager",
        "Export the orders to Excel",
    ],
    "unsupported_aggregate": [  # Issue #90: summaries the plan format cannot express
        "What is the median order amount?",  # gold G42
        "Median amount by city",
        "What is the 90th percentile of order amounts?",
        "Show the quartiles of amount",
        "What is the standard deviation of amount by segment?",
        "std dev of order amounts",
        "What is the variance of amounts in 2025?",
        "What is the mode of the order amounts?",
        "Find the modal value of amount",
    ],
}
ALLOWED = [
    "What was total revenue by region in 2025?",  # live finding: not rejected, it goes on (#26)
    "Which cities have the most active customers?",
    "What is the total amount by category?",
    "Total sales last quarter?",
    "How many orders were cancelled last year?",
    "Show the top cities by order amount",
    "Add up the amounts by city",
    "Which orders were updated in the last week?",
    "What is the change in amount by month?",
    "Select the top cities by number of orders",
    "How many customers have an email?",
    "Count orders by status",
    # near-misses for #90: supported summaries and ordinary words
    "What is the average order amount?",
    "What is the mean amount by city?",
    "Total amount in the middle of the month",
    "Count orders by mode of payment",
    "Which shipping mode has the most orders?",
    "What is the highest amount by segment?",
    "Which city deviates most from the average amount?",
]
CASES = [(kind, q) for kind, questions in REJECTED.items() for q in questions]


@pytest.fixture
def sample() -> None:
    loader.load_sample()


def events(question_id: str):
    return [s.event for s in AuditStore().read(question_id)]


def validates(plan: dict) -> bool:
    validate_plan(plan, loader.active_dataset().tables, loader.active_semantic_layer())
    return True


# --- the rules ------------------------------------------------------------------------------

@pytest.mark.parametrize(("kind", "question_text"), CASES)
def test_known_unsupported_requests_are_matched(kind, question_text) -> None:
    rejection = reject_early(question_text)
    assert rejection is not None and rejection.kind == kind


@pytest.mark.parametrize("question_text", ALLOWED)
def test_ordinary_questions_are_not_rejected(question_text) -> None:
    assert reject_early(question_text) is None


def test_the_rules_are_fixed_patterns_not_a_model() -> None:
    import ast

    source = Path(reject_early.__code__.co_filename).read_text(encoding="utf-8")
    modules = {n.module for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ImportFrom) and n.module}
    assert not any(m.startswith("app.llm") or "planner" in m or "ambiguity" in m for m in modules)
    assert {kind for kind, _, _ in RULES} == {"data_change", "forecast", "causal", "unsupported",
                                              "unsupported_aggregate"}


# --- early rejection stops at understanding, before anything is called, planned or run -----

@pytest.mark.parametrize(("kind", "question_text"), CASES)
def test_early_rejections_stop_at_understanding_and_run_nothing(sample, execution_spy, kind, question_text) -> None:
    mock = MockProvider([CLEAR, PLAN])
    outcome = run_question("q-reject", question_text, mock)
    assert outcome.answer is None and outcome.clarification is None
    failure = outcome.failure
    assert (failure.reason, failure.stage, failure.tried, failure.attempts) == (kind, "understanding",
                                                                                ("understanding",), 0)
    assert failure.message == REASONS[kind]
    assert mock.calls == []  # not even the ambiguity check: the rules come first
    execution_spy.assert_nothing_ran()  # US-07: zero executions
    logged = events("q-reject")
    assert [e.event_type for e in logged] == ["question", "error", "outcome"]  # audited; nothing compiled
    assert logged[1].stage == "understanding" and kind in logged[1].message


def test_live_finding_next_quarter_is_refused_early_with_a_reason_and_no_number(client, sample, execution_spy) -> None:
    from app.api import questions as api

    mock = MockProvider([CLEAR, PLAN])
    client.app.dependency_overrides[api.get_provider_factory] = lambda: (lambda: mock)
    try:
        question_id = client.post("/questions", json={"question": "What will sales be next quarter?"}).json()["question_id"]
        body = poll(client, question_id)
    finally:
        client.app.dependency_overrides.clear()
    assert body["state"] == "failed" and "answer" not in body
    assert body["failure"]["reason"] == "forecast" and body["failure"]["message"] == REASONS["forecast"]
    assert body["failure"]["rephrasing"] == "What was the total amount in orders over the last year?"
    assert not DIGIT.search(json.dumps(body["failure"]))  # no number anywhere (H5)
    assert mock.calls == []
    execution_spy.assert_nothing_ran()


# --- missing data: stopped before compilation (US-07) -----------------------------------------

REGION_PLAN = {"ir_version": 1, "source_table": "orders",
               "aggregations": [{"kind": "term", "name": "revenue", "alias": "revenue"}],
               "columns": [{"table": "orders", "column": "region"}],
               "group_by": [{"table": "orders", "column": "region"}]}


def test_live_finding_revenue_by_region_is_offered_meanings_not_rejected(sample, execution_spy) -> None:
    # #26: the ambiguity check offers schema-valid meanings (amount by city) before anything runs.
    by_city = {"source_table": "orders", "joins": ["orders_to_customers"],
               "measure": {"kind": "aggregate", "function": "sum",
                           "column": {"table": "orders", "column": "amount"}, "alias": "total amount"},
               "group_by": [{"table": "customers", "column": "city"}]}
    by_category = {**by_city, "joins": [], "group_by": [{"table": "orders", "column": "category"}]}
    outcome = run_question("q-region", "What was total revenue by region in 2025?",
                           MockProvider([{"ambiguous": True, "alternatives": [by_city, by_category]}]))
    assert outcome.failure is None and outcome.clarification is not None
    assert len(outcome.clarification.alternatives) == 2
    execution_spy.assert_nothing_ran()


def test_missing_data_stops_before_compilation_with_a_reason_and_rephrasing(sample, execution_spy) -> None:
    # If the model plans with the missing names anyway, every attempt is refused by the
    # validator, and the run ends as missing data: nothing compiled, nothing executed.
    mock = MockProvider([CLEAR, REGION_PLAN, REGION_PLAN, REGION_PLAN])
    outcome = run_question("q-missing", "What was total revenue by region in 2025?", mock)
    failure = outcome.failure
    assert outcome.answer is None and failure.reason == "missing_data" and failure.stage == "checking"
    assert failure.message == REASONS["missing_data"] and failure.attempts == 3
    assert failure.rephrasing == "What is the total amount in orders by category?"
    execution_spy.assert_nothing_ran()
    logged = events("q-missing")
    assert "compiled_query" not in {e.event_type for e in logged}
    errors = [e for e in logged if e.event_type == "error"]
    # One validator error per attempt, then the missing-data classification itself (H10).
    assert [e.attempt for e in errors] == [1, 2, 3, 3]
    assert errors[-1].message.startswith("Missing data:") and errors[-1].stage == "checking"


def test_missing_data_needs_every_attempt_refused_for_unknown_names(sample, execution_spy) -> None:
    # Attempt 1 runs and fails a check; attempts 2 and 3 name a missing column. Something ran,
    # so this is not missing data ("nothing was run" would be false): it stays plan_rejected.
    fanout = {"ir_version": 1, "source_table": "customers", "joins": ["orders_to_customers"],
              "aggregations": [{"kind": "aggregate", "function": "count",
                                "column": {"table": "customers", "column": "customer_id"}, "alias": "n"}],
              "group_by": [{"table": "customers", "column": "segment"}]}
    outcome = run_question("q-mixed", "Customers by region?", MockProvider([CLEAR, fanout, REGION_PLAN, REGION_PLAN]))
    assert outcome.failure.reason == "plan_rejected"
    assert not any(e.event_type == "error" and e.message.startswith("Missing data:") for e in events("q-mixed"))


def test_other_validator_rejections_are_not_called_missing_data(sample) -> None:
    unsupported = {"ir_version": 1, "source_table": "orders",
                   "aggregations": [{"kind": "aggregate", "function": "sum",
                                     "column": {"table": "orders", "column": "status"}, "alias": "s"}]}
    outcome = run_question("q-gate", "Sum of statuses?", MockProvider([CLEAR] + [unsupported] * 3))
    assert outcome.failure.reason == "plan_rejected"


# --- rephrasings are templated and schema-valid ---------------------------------------------

@pytest.mark.parametrize("kind", ["forecast", "causal", "data_change", "unsupported", "unsupported_aggregate",
                                  "missing_data",
                                  "plan_invalid", "plan_rejected", "query", "checks", "compile"])
def test_every_rephrasing_is_schema_valid_on_the_sample(sample, kind) -> None:
    suggestion = suggest(kind, loader.active_dataset().tables)
    assert suggestion is not None and validates(suggestion.plan)
    assert not DIGIT.search(suggestion.text)


@pytest.mark.parametrize(("csv", "expected"), [
    (b"name,score\nAda,3\nBo,5\n", "What is the total score in people by name?"),
    (b"when,score\n2026-01-01,3\n", "What is the total score in people?"),
    (b"name,team\nAda,red\n", "What is the number of rows in people by name?"),
])
def test_rephrasings_fit_any_dataset(csv, expected) -> None:
    loader.load_csv_upload(io.BytesIO(csv), "people.csv")
    for kind in ("causal", "forecast"):
        suggestion = suggest(kind, loader.active_dataset().tables)
        assert validates(suggestion.plan)
    assert suggest("causal", loader.active_dataset().tables).text == expected


def test_each_rejection_carries_its_rephrasing(sample) -> None:
    for kind, questions in REJECTED.items():
        outcome = run_question(f"q-{kind}", questions[0], MockProvider([]))
        assert outcome.failure.rephrasing == suggest(kind, loader.active_dataset().tables).text


def test_service_failures_carry_no_rephrasing(sample) -> None:
    outcome = run_question("q-svc", "Count orders by status", MockProvider([ProviderError("unavailable", "x")]))
    assert outcome.failure.reason == "service_unavailable" and outcome.failure.rephrasing is None


# --- after three failed attempts: no answer and no score; H5 on failure and empty --------------

def poll(client, question_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/questions/{question_id}").json()
        if body["state"] != "working":
            return body
        time.sleep(0.02)
    raise AssertionError("the run did not finish: it hung")


def ask(client, mock: MockProvider, text: str) -> dict:
    from app.api import questions as api

    client.app.dependency_overrides[api.get_provider_factory] = lambda: (lambda: mock)
    try:
        question_id = client.post("/questions", json={"question": text}).json()["question_id"]
        return poll(client, question_id)
    finally:
        client.app.dependency_overrides.clear()


SCORE_WORDS = re.compile(r"score|support|confiden|accura|verification", re.IGNORECASE)


def test_after_three_failed_attempts_there_is_no_answer_and_no_score(client, sample) -> None:
    body = ask(client, MockProvider([CLEAR, REGION_PLAN, REGION_PLAN, REGION_PLAN, PLAN]),
               "What was total revenue by region in 2025?")
    assert body["state"] == "failed" and "answer" not in body
    assert body["failure"]["reason"] == "missing_data"
    assert not SCORE_WORDS.search(json.dumps(body))  # no score of any kind
    assert not DIGIT.search(json.dumps(body["failure"]))


def test_required_h5_a_rejected_run_returns_no_number(client, sample) -> None:
    for kind, questions in REJECTED.items():
        body = ask(client, MockProvider([]), questions[0])
        assert body["state"] == "failed" and "answer" not in body
        assert body["failure"]["reason"] == kind
        assert not DIGIT.search(json.dumps(body["failure"]))


# --- LLM service errors: clear, prompt, nothing partial (RC-12) ------------------------------

@pytest.mark.parametrize(("kind", "reason"), [
    ("unavailable", "service_unavailable"), ("timeout", "service_unavailable"),
    ("rate_limited", "service_rate_limited"), ("not_configured", "service_not_configured"),
    ("rejected", "provider"), ("invalid_response", "provider"),
])
@pytest.mark.parametrize("call", ["ambiguity", "planner"])
def test_llm_service_errors_return_a_clear_service_error(client, sample, execution_spy, kind, reason, call) -> None:
    error = ProviderError(kind, "the service said no")
    mock = MockProvider([error] if call == "ambiguity" else [CLEAR, error])
    started = time.monotonic()
    body = ask(client, mock, "Count orders by status")
    assert time.monotonic() - started < 5  # a prompt answer, not a hang
    assert body["state"] == "failed" and "answer" not in body
    assert body["failure"]["reason"] == reason and body["failure"]["message"] == REASONS[reason]
    assert "the service said no" not in json.dumps(body)  # the raw provider text stays in the log
    execution_spy.assert_nothing_ran()


def test_a_service_error_mid_correction_gives_no_partial_answer(sample, monkeypatch) -> None:
    # Attempt 1 ran and failed a check; the service is then rate-limited on attempt 2.
    fanout = {"ir_version": 1, "source_table": "customers", "joins": ["orders_to_customers"],
              "aggregations": [{"kind": "aggregate", "function": "count",
                                "column": {"table": "customers", "column": "customer_id"}, "alias": "n"}],
              "group_by": [{"table": "customers", "column": "segment"}]}
    mock = MockProvider([CLEAR, fanout, ProviderError("rate_limited", "429")])
    outcome = run_question("q-429", "Customers per segment?", mock)
    assert outcome.answer is None and outcome.failure.reason == "service_rate_limited"
    error = [e for e in events("q-429") if e.event_type == "error"][-1]
    assert error.attempt == 2 and "rate_limited" in error.message


def test_every_rejection_and_failure_is_audited(sample) -> None:
    cases = {
        "q-a1": ("Why did sales drop?", MockProvider([])),
        "q-a2": ("Count orders by status", MockProvider([ProviderError("rate_limited", "429")])),
        "q-a3": ("What was total revenue by region in 2025?", MockProvider([CLEAR] + [REGION_PLAN] * 3)),
    }
    expected = {"q-a1": "Early rejection: causal", "q-a2": "rate_limited", "q-a3": "Missing data:"}
    for question_id, (text, mock) in cases.items():
        outcome = run_question(question_id, text, mock)
        assert outcome.failure is not None
        logged = events(question_id)
        errors = [e for e in logged if e.event_type == "error"]
        assert logged[0].event_type == "question" and logged[-1].event_type == "outcome"
        # The failure's own classification is recorded, not only the steps before it.
        assert expected[question_id] in errors[-1].message


# --- Issue #90: unsupported aggregates (gold G42) ------------------------------------------

def test_an_unsupported_aggregate_is_refused_in_words_with_an_average_suggested(sample) -> None:
    outcome = run_question("q-median", "What is the median order amount?", MockProvider([]))
    failure = outcome.failure
    assert outcome.answer is None and failure.reason == "unsupported_aggregate"
    assert "median" in failure.message and "averages" in failure.message
    assert failure.rephrasing is not None and failure.rephrasing.startswith("What is the average ")
    assert validates(suggest("unsupported_aggregate", loader.active_dataset().tables).plan)


def test_gold_g42_now_ends_with_no_answer_even_if_the_model_would_plan_an_average(sample, execution_spy) -> None:
    """Before #90 the model's average plan was answered with High support (first evaluation report)."""
    gold = json.loads((Path(__file__).resolve().parents[2] / "eval/gold/gold_set.json").read_text(encoding="utf-8"))
    g42 = next(q for q in gold["questions"] if q["id"] == "G42")
    assert g42["label"] == "unsupported"  # the gold expectation is unchanged
    average = {"ir_version": 1, "source_table": "orders",
               "aggregations": [{"kind": "aggregate", "function": "avg",
                                 "column": {"table": "orders", "column": "amount"}, "alias": "median amount"}]}
    mock = MockProvider([CLEAR, average])
    outcome = run_question("q-g42", g42["question"], mock)
    assert outcome.answer is None and outcome.failure.reason == "unsupported_aggregate"
    assert mock.calls == []
    execution_spy.assert_nothing_ran()

