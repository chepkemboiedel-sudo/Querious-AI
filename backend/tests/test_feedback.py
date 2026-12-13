"""Issue #40 (TMP-31): answer feedback, stored as a new audit event.

US-09, RC-09; H10; POLICY P-7, E-1. Every test uses the scripted mock provider (AR-11).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from app.audit.events import AuditStore
from app.llm.mock import MockProvider
from app.pipeline import loader

FIXTURES = Path(__file__).parent / "fixtures"
PLAN = json.loads((FIXTURES / "planner" / "valid_active_customers_by_city.json").read_text(encoding="utf-8"))
UNKNOWN_COLUMN = {**PLAN, "columns": [{"table": "customers", "column": "region"}],
                  "group_by": [{"table": "customers", "column": "region"}]}
CLEAR = {"ambiguous": False, "alternatives": []}


@pytest.fixture
def api(client):
    from app.api import questions as api_module

    loader.load_sample()
    mock = MockProvider([])
    client.app.dependency_overrides[api_module.get_provider_factory] = lambda: (lambda: mock)
    yield client, mock, api_module
    client.app.dependency_overrides.clear()
    with api_module._lock:
        api_module._runs.clear()


def ask(client, mock, text: str, *responses) -> str:
    for response in responses:
        mock.add_response(response)
    question_id = client.post("/questions", json={"question": text}).json()["question_id"]
    deadline = time.monotonic() + 20
    while client.get(f"/questions/{question_id}").json()["state"] == "working":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return question_id


def rate(client, question_id: str, rating: str):
    return client.post(f"/questions/{question_id}/feedback", json={"rating": rating})


def test_a_rating_is_stored_with_the_matching_audit_record(api) -> None:
    client, mock, _ = api
    question_id = ask(client, mock, "Which cities have active customers?", CLEAR, PLAN)
    assert rate(client, question_id, "correct").json() == {"question_id": question_id, "rating": "correct"}
    events = [s.event for s in AuditStore().read(question_id)]
    feedback = [e for e in events if e.event_type == "feedback"]
    answer = next(e for e in events if e.event_type == "answer")
    assert [(f.rating, f.question_id, f.attempt) for f in feedback] == [("correct", question_id, answer.attempt)]


def test_flag_an_issue_is_stored_as_incorrect_and_the_latest_counts(api) -> None:
    client, mock, _ = api
    question_id = ask(client, mock, "Which cities have active customers?", CLEAR, PLAN)
    rate(client, question_id, "correct")
    rate(client, question_id, "incorrect")
    rows = {r["question_id"]: r for r in client.get("/history").json()["questions"]}
    assert rows[question_id]["rating"] == "incorrect"


def test_the_rating_is_visible_when_reopened_after_a_restart(api) -> None:
    client, mock, api_module = api
    question_id = ask(client, mock, "Which cities have active customers?", CLEAR, PLAN)
    with api_module._lock:
        api_module._runs.clear()  # as after a restart
    assert rate(client, question_id, "correct").status_code == 200  # rate a reopened answer
    reopened = client.get(f"/history/{question_id}").json()
    assert (reopened["record"]["rating"], reopened["record"]["rating_label"]) == ("correct", "Marked correct")


def test_rating_never_changes_the_answer_evidence_or_support(api) -> None:
    client, mock, _ = api
    question_id = ask(client, mock, "Which cities?", CLEAR, UNKNOWN_COLUMN, PLAN)
    before = (client.get(f"/questions/{question_id}").json(), client.get(f"/questions/{question_id}/evidence").json(),
              client.get(f"/questions/{question_id}/replay").json(), client.get(f"/history/{question_id}").json()["status"])
    rate(client, question_id, "incorrect")
    after = (client.get(f"/questions/{question_id}").json(), client.get(f"/questions/{question_id}/evidence").json(),
             client.get(f"/questions/{question_id}/replay").json(), client.get(f"/history/{question_id}").json()["status"])
    assert after == before


def test_the_store_stays_append_only(api) -> None:
    client, mock, _ = api
    question_id = ask(client, mock, "Which cities have active customers?", CLEAR, PLAN)
    before = [(s.sequence, s.event.model_dump(mode="json")) for s in AuditStore().read(question_id)]
    rate(client, question_id, "correct")
    rate(client, question_id, "incorrect")
    after = [(s.sequence, s.event.model_dump(mode="json")) for s in AuditStore().read(question_id)]
    assert after[: len(before)] == before  # earlier events unchanged
    assert [e["event_type"] for _, e in after[len(before):]] == ["feedback", "feedback"]


def test_rating_runs_nothing_and_calls_no_model(api, execution_spy) -> None:
    client, mock, _ = api
    question_id = ask(client, mock, "Which cities have active customers?", CLEAR, PLAN)
    calls = len(mock.calls)
    execution_spy.statements.clear()
    execution_spy.connections.clear()
    rate(client, question_id, "correct")
    execution_spy.assert_nothing_ran()
    assert len(mock.calls) == calls


def test_only_a_released_answer_can_be_rated(api) -> None:
    client, mock, _ = api
    failed = ask(client, mock, "Which regions?", CLEAR, UNKNOWN_COLUMN, UNKNOWN_COLUMN, UNKNOWN_COLUMN)
    assert rate(client, failed, "correct").status_code == 409
    assert rate(client, "nope", "correct").status_code == 404
    assert not [s for s in AuditStore().read(failed) if s.event.event_type == "feedback"]


def test_the_pipeline_writes_the_rating_and_refuses_what_cannot_be_rated(api) -> None:
    """The write goes through the pipeline (ARCHITECTURE §4); the API maps refusals to 404 / 409."""
    from app.pipeline.feedback import FeedbackRefused, record_feedback

    client, mock, _ = api
    answered = ask(client, mock, "Which cities have active customers?", CLEAR, PLAN)
    assert record_feedback(answered, "incorrect") == "incorrect"
    with pytest.raises(FeedbackRefused) as unknown:
        record_feedback("nope", "correct")
    assert unknown.value.reason == "unknown_question"
    failed = ask(client, mock, "Which regions?", CLEAR, UNKNOWN_COLUMN, UNKNOWN_COLUMN, UNKNOWN_COLUMN)
    with pytest.raises(FeedbackRefused) as not_answered:
        record_feedback(failed, "correct")
    assert not_answered.value.reason == "not_answered"


@pytest.mark.parametrize("body", [{"rating": "great"}, {"rating": "correct", "comment": "nice"}, {}])
def test_only_correct_or_incorrect_and_no_free_text(api, body) -> None:
    client, mock, _ = api
    question_id = ask(client, mock, "Which cities have active customers?", CLEAR, PLAN)
    assert client.post(f"/questions/{question_id}/feedback", json=body).status_code == 422
