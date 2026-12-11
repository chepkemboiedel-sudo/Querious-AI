"""Issue #30 (TMP-21): what the failure screen needs from a failed run.

The attempt list, how many attempts ran a query, and a message that never says "nothing was
run" once a query has run (from the #29 review, PR #72). H5: the failure object itself still
holds no number. Mock provider only (AR-11).
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from app.llm.mock import MockProvider
from app.llm.provider import ProviderError
from app.pipeline import loader
from app.pipeline.question import REASONS, REASONS_AFTER_RUN, run_question

FIXTURES = Path(__file__).parent / "fixtures"
PLAN = json.loads((FIXTURES / "planner" / "valid_active_customers_by_city.json").read_text(encoding="utf-8"))
MALFORMED = json.loads((FIXTURES / "planner" / "malformed_plan.json").read_text(encoding="utf-8"))
CLEAR = {"ambiguous": False, "alternatives": []}
DIGIT = re.compile(r"\d")
# Runs, then fails the row-multiplication check.
FANOUT = {"ir_version": 1, "source_table": "customers", "joins": ["orders_to_customers"],
          "aggregations": [{"kind": "aggregate", "function": "count",
                            "column": {"table": "customers", "column": "customer_id"}, "alias": "n"}],
          "group_by": [{"table": "customers", "column": "segment"}]}
# Refused by the validator: a column that does not exist.
UNKNOWN = {**PLAN, "columns": [{"table": "customers", "column": "region"}],
           "group_by": [{"table": "customers", "column": "region"}]}


@pytest.fixture
def sample() -> None:
    loader.load_sample()


def test_every_reason_that_says_nothing_ran_has_a_wording_for_after_a_query() -> None:
    # Reasons that can end a run after an earlier attempt ran a query.
    possible_after_a_query = {"provider", "service_unavailable", "service_rate_limited",
                              "service_not_configured", "plan_invalid", "plan_rejected", "compile"}
    assert set(REASONS_AFTER_RUN) == possible_after_a_query
    for reason, text in REASONS_AFTER_RUN.items():
        assert "nothing was run" not in text and not DIGIT.search(text)
        assert "nothing was run" in REASONS[reason]
    for reason in ("query", "checks"):  # these fail at running: their texts never said it
        assert "nothing was run" not in REASONS[reason]


@pytest.mark.parametrize(("third", "reason"), [
    (UNKNOWN, "plan_rejected"), (MALFORMED, "plan_invalid"),
    (ProviderError("rate_limited", "429"), "service_rate_limited"),
])
def test_after_a_query_ran_the_message_never_says_nothing_was_run(sample, third, reason) -> None:
    outcome = run_question("q-ran", "Customers?", MockProvider([CLEAR, FANOUT, UNKNOWN, third]))
    failure = outcome.failure
    assert failure.reason == reason and outcome.queries_run == 1
    assert "nothing was run" not in failure.message and failure.message == REASONS_AFTER_RUN[reason]


def test_with_no_query_run_the_message_says_so(sample) -> None:
    outcome = run_question("q-none", "Customers?", MockProvider([CLEAR, MALFORMED, UNKNOWN, MALFORMED]))
    assert outcome.queries_run == 0 and outcome.failure.message == REASONS["plan_invalid"]


def test_the_attempt_log_records_how_each_attempt_ended(sample) -> None:
    outcome = run_question("q-log", "Customers?", MockProvider([CLEAR, FANOUT, MALFORMED, UNKNOWN]))
    assert [(r.attempt, r.stage, r.reason, r.ran_query) for r in outcome.attempt_log] == [
        (1, "running", "checks", True), (2, "planning", "plan_invalid", False),
        (3, "checking", "plan_rejected", False)]
    assert outcome.queries_run == 1


def test_an_answered_attempt_is_logged_too(sample) -> None:
    outcome = run_question("q-ok", "Customers?", MockProvider([CLEAR, MALFORMED, PLAN]))
    assert [(r.attempt, r.reason, r.ran_query) for r in outcome.attempt_log] == [
        (1, "plan_invalid", False), (2, "answered", True)]


def test_a_query_error_counts_as_a_query_that_ran(sample, monkeypatch) -> None:
    from app.pipeline import question
    from app.pipeline.executor import QueryDatabaseError

    def broken(sql, **kwargs):
        raise QueryDatabaseError("BinderException", "no")

    monkeypatch.setattr(question, "run_select", broken)
    outcome = run_question("q-db", "Customers?", MockProvider([CLEAR, PLAN, PLAN, PLAN]))
    assert outcome.queries_run == 3 and outcome.failure.reason == "query"


def test_an_early_rejection_has_no_attempts(sample) -> None:
    outcome = run_question("q-early", "Why did sales drop?", MockProvider([]))
    assert outcome.attempt_log == [] and outcome.queries_run == 0


def poll(client, question_id: str) -> dict:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        body = client.get(f"/questions/{question_id}").json()
        if body["state"] != "working":
            return body
        time.sleep(0.02)
    raise AssertionError("the run did not finish")


def test_the_status_reports_attempts_and_queries_run_beside_a_number_free_failure(client, sample) -> None:
    from app.api import questions as api

    mock = MockProvider([CLEAR, FANOUT, UNKNOWN, UNKNOWN])
    client.app.dependency_overrides[api.get_provider_factory] = lambda: (lambda: mock)
    try:
        question_id = client.post("/questions", json={"question": "Customers by segment?"}).json()["question_id"]
        body = poll(client, question_id)
    finally:
        client.app.dependency_overrides.clear()
    assert body["state"] == "failed" and "answer" not in body
    assert body["queries_run"] == 1
    assert body["attempts"] == [
        {"attempt": 1, "stage": "running", "reason": "checks", "ran_query": True},
        {"attempt": 2, "stage": "checking", "reason": "plan_rejected", "ran_query": False},
        {"attempt": 3, "stage": "checking", "reason": "plan_rejected", "ran_query": False},
    ]
    assert not DIGIT.search(json.dumps(body["failure"]))  # H5: still no number in the failure
    assert "nothing was run" not in body["failure"]["message"]
