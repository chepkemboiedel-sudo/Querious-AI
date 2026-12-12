"""Issue #41 (TMP-32): up to three schema-validated follow-up questions.

US-10, RC-21; H1, H4, H8, H9; POLICY P-6. Every test uses the scripted mock provider (AR-11).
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
from app.pipeline import followups, loader
from app.pipeline.followups import MAX_FOLLOW_UPS, build_follow_ups
from app.pipeline.ir import parse_plan
from app.pipeline.question import run_question
from app.pipeline.validator import validate_plan

FIXTURES = Path(__file__).parent / "fixtures"
PLAN = json.loads((FIXTURES / "planner" / "valid_active_customers_by_city.json").read_text(encoding="utf-8"))
CLEAR = {"ambiguous": False, "alternatives": []}
BY_CATEGORY = {"ir_version": 1, "source_table": "orders",
               "aggregations": [{"kind": "aggregate", "function": "sum",
                                 "column": {"table": "orders", "column": "amount"}, "alias": "total"}],
               "group_by": [{"table": "orders", "column": "category"}]}
COUNT = {"ir_version": 1, "source_table": "orders",
         "aggregations": [{"kind": "aggregate", "function": "count", "alias": "orders"}]}
# Never a cause, a forecast or data that is not there (RC-21, POLICY P-6).
CLAIMS = re.compile(r"\b(why|because|cause\w*|caused|drive\w*|due to|predict\w*|forecast\w*|will|next|"
                    r"future|expect\w*|projected)\b", re.IGNORECASE)


@pytest.fixture
def sample() -> None:
    loader.load_sample()


def follow_ups_for(plan: dict, question: str | None = None):
    summary, layer = loader.active_dataset(), loader.active_semantic_layer()
    validated = validate_plan(parse_plan(plan), summary.tables, layer)
    return build_follow_ups(validated, summary.tables, layer, question)


# --- templates and validation --------------------------------------------------------------

def test_a_grouped_total_gets_three_validated_follow_ups(sample) -> None:
    shown = follow_ups_for(BY_CATEGORY)
    assert [f.question for f in shown] == [
        "What is the total amount by status?",
        "What is the total amount by month of order date?",
        "Which 5 category values have the highest total amount?",
    ]
    assert shown[0].basis == "orders.amount · orders.status"


def test_at_most_three(sample) -> None:
    for plan in (BY_CATEGORY, COUNT, PLAN):
        assert len(follow_ups_for(plan)) <= MAX_FOLLOW_UPS


def test_every_follow_up_plan_validates(sample, monkeypatch) -> None:
    summary, layer = loader.active_dataset(), loader.active_semantic_layer()
    validated = validate_plan(parse_plan(BY_CATEGORY), summary.tables, layer)
    candidates = followups._candidates(validated, summary.tables, layer)
    shown = {f.question for f in build_follow_ups(validated, summary.tables, layer)}
    for text, _basis, plan in candidates:
        if text in shown:
            validate_plan(parse_plan(plan), summary.tables, layer)  # raises if it does not validate


def test_a_template_that_does_not_validate_is_never_shown(sample, monkeypatch) -> None:
    real = followups._candidates

    def with_missing_column(validated, tables, semantic):
        bad = {**BY_CATEGORY, "columns": [{"table": "orders", "column": "region"}],
               "group_by": [{"table": "orders", "column": "region"}]}
        return [("What is the total amount by region?", ["orders.region"], bad)] + real(validated, tables, semantic)

    monkeypatch.setattr(followups, "_candidates", with_missing_column)
    shown = [f.question for f in follow_ups_for(BY_CATEGORY)]
    assert "What is the total amount by region?" not in shown and shown


def test_no_valid_suggestion_means_none_is_shown(sample, monkeypatch) -> None:
    monkeypatch.setattr(followups, "validate_plan", lambda *a, **k: (_ for _ in ()).throw(ValueError("no")))
    assert follow_ups_for(BY_CATEGORY) == ()


def test_a_dataset_with_no_category_or_date_column_gets_no_unsupported_suggestion() -> None:
    # Missing-column fixture: only numbers, so no template has a column to group or bucket by.
    loader.load_csv_upload(io.BytesIO(b"price,quantity\n1.5,2\n2.5,3\n"), "numbers.csv")
    summary, layer = loader.active_dataset(), loader.active_semantic_layer()
    table = summary.tables[0].name
    plan = {"ir_version": 1, "source_table": table,
            "aggregations": [{"kind": "aggregate", "function": "sum",
                              "column": {"table": table, "column": "price"}, "alias": "total"}]}
    validated = validate_plan(parse_plan(plan), summary.tables, layer)
    assert build_follow_ups(validated, summary.tables, layer) == ()


@pytest.mark.parametrize("plan", [BY_CATEGORY, COUNT, PLAN])
def test_suggestions_never_claim_causes_forecasts_or_missing_data(sample, plan) -> None:
    for follow_up in follow_ups_for(plan):
        assert not CLAIMS.search(follow_up.question), follow_up.question
        assert not re.search(r"\d+\.\d+", follow_up.question)  # no values from the data


def test_the_question_just_asked_is_not_suggested_again(sample) -> None:
    first = follow_ups_for(BY_CATEGORY)[0].question
    assert first not in [f.question for f in follow_ups_for(BY_CATEGORY, question=first)]


def test_follow_ups_need_no_model_call(sample) -> None:
    mock = MockProvider([CLEAR, BY_CATEGORY])
    outcome = run_question("q-fu", "Total by category", mock)
    assert len(outcome.answer.follow_ups) == 3
    assert len(mock.calls) == 2  # the ambiguity check and the plan; nothing for the follow-ups


# --- in the pipeline and the API -----------------------------------------------------------------

def test_a_forecast_question_gets_no_follow_ups(sample) -> None:
    outcome = run_question("q-fc", "What will sales be next quarter?", MockProvider([]))
    assert outcome.answer is None and outcome.failure.reason == "forecast"


def test_a_failed_run_gets_no_follow_ups(client, sample) -> None:
    from app.api import questions as api

    mock = MockProvider([CLEAR] + [{**BY_CATEGORY, "group_by": [{"table": "orders", "column": "region"}]}] * 3)
    client.app.dependency_overrides[api.get_provider_factory] = lambda: (lambda: mock)
    try:
        question_id = client.post("/questions", json={"question": "Total by region"}).json()["question_id"]
        body = _wait(client, question_id)
    finally:
        client.app.dependency_overrides.clear()
    assert body["state"] == "failed" and "follow_ups" not in json.dumps(body)


def _wait(client, question_id: str) -> dict:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        body = client.get(f"/questions/{question_id}").json()
        if body["state"] != "working":
            return body
        time.sleep(0.02)
    raise AssertionError("the run did not finish")


def test_selecting_a_follow_up_starts_a_new_question_with_its_own_audit_record(client, sample) -> None:
    from app.api import questions as api

    mock = MockProvider([CLEAR, BY_CATEGORY, CLEAR, COUNT])
    client.app.dependency_overrides[api.get_provider_factory] = lambda: (lambda: mock)
    try:
        first_id = client.post("/questions", json={"question": "Total by category"}).json()["question_id"]
        answer = _wait(client, first_id)["answer"]
        chosen = answer["follow_ups"][0]
        assert set(chosen) == {"question", "basis"}
        second_id = client.post("/questions", json={"question": chosen["question"]}).json()["question_id"]
        second = _wait(client, second_id)
    finally:
        client.app.dependency_overrides.clear()
    assert second_id != first_id and second["state"] == "done"
    events = [s.event for s in AuditStore().read(second_id)]
    # A new question: its own record, through clarification, planning, validation, execution and checks.
    types = [e.event_type for e in events]
    assert events[0].question == chosen["question"]
    for step in ("clarification", "plan_attempt", "risk_classification", "compiled_query", "execution",
                 "check_result", "trust_assessment"):
        assert step in types
    assert len(mock.calls) == 4  # the follow-up was asked of the model like any question
