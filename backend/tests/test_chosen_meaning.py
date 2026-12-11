"""Issue #27 (TMP-17): the meaning chosen on the Clarify screen comes back with the answer.

US-04, RC-20; H7, H9. The answer response carries the chosen meaning's templated text, so
screen 6 "How I read your question" can show it. Every test uses the mock provider (AR-11).
"""

from __future__ import annotations

import pytest

from app.audit.events import AuditStore
from app.llm.mock import MockProvider
from app.pipeline import loader
from app.pipeline.question import continue_question, run_question
from tests.test_ambiguity import AMBIGUOUS, CLEAR, PLAN_BY_CITY, PLAN_BY_SEGMENT, QUESTION, TODAY, api_mock, ask, settle  # noqa: F401


@pytest.fixture
def sample() -> None:
    loader.load_sample()


def test_answer_carries_the_chosen_meaning(sample) -> None:
    mock = MockProvider([AMBIGUOUS, PLAN_BY_CITY])
    first = run_question("q-meaning", QUESTION, mock, today=TODAY)
    outcome = continue_question("q-meaning", QUESTION, first.clarification, 1, mock, today=TODAY)
    city = first.clarification.alternatives[0].text
    assert outcome.answer.chosen_meaning == {
        "measure": city.measure, "grouping": city.grouping, "time_period": city.time_period}


def test_a_clear_question_has_no_chosen_meaning(sample) -> None:
    outcome = run_question("q-clear", "What was the total amount by city in 2025?",
                           MockProvider([CLEAR, PLAN_BY_CITY]), today=TODAY)
    assert outcome.answer.chosen_meaning is None


def test_api_answer_response_returns_the_chosen_meaning(client, sample, api_mock) -> None:
    api_mock.add_response(AMBIGUOUS)
    api_mock.add_response(PLAN_BY_SEGMENT)
    question_id = ask(client)
    offered = settle(client, question_id)["alternatives"]
    assert client.post(f"/questions/{question_id}/selection", json={"alternative_id": 2}).status_code == 202
    answer = settle(client, question_id)["answer"]
    segment = offered[1]
    assert answer["chosen_meaning"] == {k: segment[k] for k in ("measure", "grouping", "time_period")}
    # The same choice is in the audit log (RC-20).
    choice = [s.event for s in AuditStore().read(question_id) if s.event.event_type == "clarification_choice"]
    assert choice[0].choice == 2
