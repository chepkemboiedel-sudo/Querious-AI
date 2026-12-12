"""Issue #37 (TMP-28): the complete RC-09 audit record (audit events v8, ADR 0007).

RC-09, RC-22, US-06, US-08, US-09; H4, H5, H10; AR-7, AR-9; POLICY E-3, P-7, D-1. Every test
uses the scripted mock provider (AR-11). One test per question path (released, clarified,
corrected, failed) asserts every RC-09 field of the record.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import sqlite3
from pathlib import Path

import pytest

from app.audit.events import (
    EVENT_SCHEMA_VERSION,
    AnswerEvent,
    AttemptOutcomeEvent,
    AuditStore,
    CapabilityEvent,
    FeedbackEvent,
    OutcomeEvent,
    QuestionEvent,
    UnknownEvent,
)
from app.llm.mock import MockProvider
from app.pipeline import loader
from app.pipeline.ir import IR_VERSION
from app.pipeline.question import REASONS, continue_question, run_question
from app.pipeline.risk import CHECK_REGISTRY_VERSION, RISK_POLICY_VERSION
from app.pipeline.trust import STAGE_CHECKS, TRUST_POLICY_VERSION
from app.semantic.schema import FORMAT_VERSION

FIXTURES = Path(__file__).parent / "fixtures"
PLAN = json.loads((FIXTURES / "planner" / "valid_active_customers_by_city.json").read_text(encoding="utf-8"))
UNKNOWN_COLUMN = {**PLAN, "columns": [{"table": "customers", "column": "region"}],
                  "group_by": [{"table": "customers", "column": "region"}]}
CLEAR = {"ambiguous": False, "alternatives": []}
TODAY = dt.date(2026, 12, 10)

TOTAL_AMOUNT = {"kind": "aggregate", "function": "sum",
                "column": {"table": "orders", "column": "amount"}, "alias": "total amount"}
YEAR_2025 = {"kind": "between", "column": {"table": "orders", "column": "order_date"},
             "low": "2025-01-01", "high": "2025-12-31"}


def _alternative(column: str) -> dict:
    return {"source_table": "orders", "joins": ["orders_to_customers"], "measure": copy.deepcopy(TOTAL_AMOUNT),
            "group_by": [{"table": "customers", "column": column}], "time_period": copy.deepcopy(YEAR_2025)}


AMBIGUOUS = {"ambiguous": True, "alternatives": [_alternative("city"), _alternative("segment")]}
PLAN_BY_CITY = {"ir_version": 1, "source_table": "orders", "joins": ["orders_to_customers"],
                "aggregations": [TOTAL_AMOUNT], "filters": [YEAR_2025],
                "group_by": [{"table": "customers", "column": "city"}]}


@pytest.fixture
def sample() -> None:
    loader.load_sample()


def record(question_id: str) -> list:
    return [s.event for s in AuditStore().read(question_id)]


def of(events: list, kind: str) -> list:
    return [e for e in events if e.event_type == kind]


def assert_question_fields(events: list) -> None:
    """Timestamps, the question, the dataset fingerprint and the schema / semantic-layer versions."""
    [asked] = of(events, "question")
    assert asked.question and asked.dataset_fingerprint == loader.active_dataset().fingerprint
    assert asked.semantic_version == loader.active_semantic_layer().version
    assert asked.semantic_format_version == FORMAT_VERSION and asked.ir_version == IR_VERSION
    assert all(e.timestamp.utcoffset() == dt.timedelta(0) for e in events)
    assert all(e.schema_version == EVENT_SCHEMA_VERSION for e in events)


def assert_attempt_fields(events: list, attempt: int, *, released: bool) -> None:
    """One attempt that reached the data: plan, model, capability, risk, SQL, checks, trust."""
    mine = [e for e in events if e.attempt == attempt]
    [plan] = of(mine, "plan_attempt")
    assert plan.plan is not None and plan.model == "mock" and plan.prompt_version  # E-3: the model is recorded
    [capability] = of(mine, "capability")
    assert capability.supported is True and capability.issues == []
    [risk] = of(mine, "risk_classification")
    assert risk.policy_version == RISK_POLICY_VERSION and risk.registry_version == CHECK_REGISTRY_VERSION
    [compiled] = of(mine, "compiled_query")
    assert compiled.sql.upper().startswith("SELECT") and compiled.semantic_version
    [execution] = of(mine, "execution")
    assert execution.row_count >= 0
    # Every required check is recorded with one outcome: passed, failed or unavailable (warning
    # is a passed check that flags something, POLICY P-8).
    required = {c["check"] for c in risk.checks if c["mandatory"]}
    outcomes = {c.check: c.outcome for c in of(mine, "check_result")}
    # The stage checks (schema validation, read-only safety, limits) are the stages themselves.
    assert required - set(STAGE_CHECKS) <= set(outcomes)
    assert set(outcomes.values()) <= {"passed", "failed", "warning", "unavailable"}
    [attempt_outcome] = of(mine, "attempt_outcome")
    assert attempt_outcome.ran_query is True
    if released:
        [trust] = of(mine, "trust_assessment")
        assert trust.policy_version == TRUST_POLICY_VERSION and trust.signals and trust.reasons
        [provenance] = of(mine, "provenance")
        assert provenance.dataset_fingerprint == loader.active_dataset().fingerprint
        assert attempt_outcome.label == "answer_released"
    else:
        assert attempt_outcome.label == "executed_failed_checks"


def assert_released_answer(events: list, outcome) -> None:
    [answer] = of(events, "answer")
    shown = outcome.answer
    assert answer.status == shown.status and answer.headline == shown.headline and answer.summary == shown.summary
    assert answer.how_i_read == list(shown.how_i_read) and answer.plan_steps == list(shown.plan_steps)
    assert answer.columns == list(shown.columns) and answer.row_count == shown.row_count
    assert answer.follow_ups == list(shown.follow_ups)  # owner decision 4A: the follow-ups as shown
    assert answer.rows == [list(row) for row in json.loads(json.dumps(shown.rows, default=float))]
    [ended] = of(events, "outcome")[-1:]
    assert ended.state == shown.status and ended.reason is None and ended.attempts == outcome.attempts


# --- the four question paths --------------------------------------------------------------

def test_a_released_question_records_every_field(sample) -> None:
    outcome = run_question("q-rel", "Which cities?", MockProvider([CLEAR, PLAN]), today=TODAY)
    assert outcome.answer is not None
    events = record("q-rel")
    assert_question_fields(events)
    [clarification] = of(events, "clarification")
    assert clarification.ambiguous is False and clarification.model == "mock"
    assert_attempt_fields(events, 1, released=True)
    assert_released_answer(events, outcome)
    assert of(events, "answer")[0].follow_ups  # this answer had follow-ups, and they were recorded
    assert of(events, "error") == [] and of(events, "feedback") == []


def test_a_clarified_question_records_every_field(sample) -> None:
    mock = MockProvider([AMBIGUOUS, PLAN_BY_CITY])
    first = run_question("q-clar", "What was total revenue by region in 2025?", mock, today=TODAY)
    assert of(record("q-clar"), "outcome")[-1].state == "clarify"
    outcome = continue_question("q-clar", "What was total revenue by region in 2025?", first.clarification, 1,
                                mock, today=TODAY)
    events = record("q-clar")
    assert_question_fields(events)
    [clarification] = of(events, "clarification")
    assert clarification.ambiguous is True and len(clarification.alternatives) == 2
    [choice] = of(events, "clarification_choice")
    assert choice.choice == 1 and choice.valid is True  # the clarification choice
    assert_attempt_fields(events, 1, released=True)
    assert_released_answer(events, outcome)
    assert [e.state for e in of(events, "outcome")] == ["clarify", "answered"]
    [answer] = of(events, "answer")
    assert answer.chosen_meaning == outcome.answer.chosen_meaning is not None


def test_a_corrected_question_records_every_attempt(sample) -> None:
    outcome = run_question("q-cor", "Which cities?", MockProvider([CLEAR, UNKNOWN_COLUMN, PLAN]), today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 2
    events = record("q-cor")
    assert_question_fields(events)
    first = [e for e in events if e.attempt == 1]
    [capability] = of(first, "capability")
    assert capability.supported is False and capability.issues[0]["code"] == "unknown_column"
    [error] = of(first, "error")
    assert error.stage == "checking"
    [attempt_one] = of(first, "attempt_outcome")
    assert (attempt_one.label, attempt_one.reason, attempt_one.ran_query) == ("not_executed", "plan_rejected", False)
    assert of(first, "compiled_query") == [] and of(first, "execution") == []
    assert_attempt_fields(events, 2, released=True)
    assert_released_answer(events, outcome)
    assert [e.attempt for e in of(events, "attempt_outcome")] == [1, 2]


def test_a_failed_question_records_every_field_and_no_answer(sample) -> None:
    outcome = run_question("q-fail", "Which cities?", MockProvider([CLEAR] + [UNKNOWN_COLUMN] * 3), today=TODAY)
    assert outcome.failure is not None and outcome.answer is None
    events = record("q-fail")
    assert_question_fields(events)
    assert [e.label for e in of(events, "attempt_outcome")] == ["not_executed"] * 3
    assert len(of(events, "plan_attempt")) == len(of(events, "capability")) == 3
    assert of(events, "answer") == []  # no answer, so no result summary and no number (H5)
    [ended] = of(events, "outcome")
    failure = outcome.failure
    assert (ended.state, ended.reason, ended.stage, ended.message) == ("failed", failure.reason, failure.stage,
                                                                       REASONS[failure.reason])
    assert ended.attempts == 3 and ended.queries_run == 0 and ended.tried == list(failure.tried)
    assert ended.rephrasing == failure.rephrasing


def test_a_failed_check_is_labelled_executed_but_failed_checks(sample, monkeypatch) -> None:
    from app.pipeline import question
    from app.pipeline.checks import CheckOutcome

    calls = {"n": 0}
    real = question.RESULT_CHECKS

    def fail_first(validated, compiled, result):
        calls["n"] += 1
        outcomes = list(real(validated, compiled, result))
        if calls["n"] == 1:
            outcomes[0] = CheckOutcome(outcomes[0].check, "failed", "forced for the test", outcomes[0].config_version)
        return outcomes

    monkeypatch.setattr(question, "RESULT_CHECKS", fail_first)
    outcome = run_question("q-chk", "Which cities?", MockProvider([CLEAR, PLAN, PLAN]), today=TODAY)
    assert outcome.answer is not None
    events = record("q-chk")
    assert_attempt_fields(events, 1, released=False)
    assert_attempt_fields(events, 2, released=True)
    assert "failed" in {c.outcome for c in of(events, "check_result") if c.attempt == 1}


def test_an_early_rejection_still_records_the_question_and_its_outcome(sample) -> None:
    run_question("q-early", "Why did sales drop in March?", MockProvider([]), today=TODAY)
    events = record("q-early")
    assert_question_fields(events)
    assert [e.event_type for e in events] == ["question", "error", "outcome"]
    assert events[-1].state == "failed" and events[-1].reason == "causal" and events[-1].queries_run == 0


def test_no_dataset_records_the_question_without_versions(tmp_path) -> None:
    run_question("q-none", "Which cities?", MockProvider([]), today=TODAY)
    [asked, _error, ended] = record("q-none")
    assert asked.dataset_fingerprint is None and asked.semantic_version is None and asked.ir_version == IR_VERSION
    assert ended.reason == "no_dataset"


# --- result values stay in the answer event only (H4, D-1) ---------------------------------

def test_only_the_answer_event_holds_result_values(sample) -> None:
    outcome = run_question("q-vals", "Which cities?", MockProvider([CLEAR, PLAN]), today=TODAY)
    cities = {row[0] for row in outcome.answer.rows}
    assert cities
    for event in record("q-vals"):
        text = event.model_dump_json()
        if event.event_type != "answer":
            assert not any(f'"{city}"' in text for city in cities), event.event_type


def test_the_model_never_sees_the_answer_event(sample) -> None:
    mock = MockProvider([CLEAR, PLAN])
    run_question("q-first", "Which cities?", mock, today=TODAY)
    [answer] = of(record("q-first"), "answer")
    second = MockProvider([CLEAR, PLAN])
    run_question("q-second", "Which cities?", second, today=TODAY)
    for call in second.calls:
        assert not any(f'"{row[0]}"' in call.prompt for row in answer.rows)


# --- feedback and the append-only store -----------------------------------------------------

def test_feedback_is_a_new_event_and_the_latest_counts(sample) -> None:
    run_question("q-fb", "Which cities?", MockProvider([CLEAR, PLAN]), today=TODAY)
    store = AuditStore()
    before = [s.event for s in store.read("q-fb")]
    store.append(FeedbackEvent(question_id="q-fb", rating="correct"))
    store.append(FeedbackEvent(question_id="q-fb", rating="incorrect"))
    after = [s.event for s in store.read("q-fb")]
    assert after[:len(before)] == before  # nothing earlier changed
    assert [e.rating for e in of(after, "feedback")] == ["correct", "incorrect"]
    with pytest.raises(ValueError):
        FeedbackEvent(question_id="q", rating="maybe")


def test_the_store_stays_append_only(sample) -> None:
    run_question("q-ao", "Which cities?", MockProvider([CLEAR, PLAN]), today=TODAY)
    path = AuditStore().path
    with sqlite3.connect(path) as connection:
        for statement in ("UPDATE audit_events SET data = '{}' WHERE event_type = 'answer'",
                          "DELETE FROM audit_events WHERE event_type = 'outcome'"):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                connection.execute(statement)
    assert not hasattr(AuditStore, "update") and not hasattr(AuditStore, "delete")


@pytest.mark.parametrize("event", [
    CapabilityEvent(question_id="q", attempt=1, supported=False,
                    issues=[{"field": "columns[0]", "code": "unknown_column", "item": "region", "problem": "x"}]),
    AttemptOutcomeEvent(question_id="q", attempt=1, stage="checking", reason="plan_rejected", ran_query=False,
                        label="not_executed"),
    AnswerEvent(question_id="q", attempt=1, status="answered", headline="h", columns=["city"], rows=[["A"]],
                row_count=1, truncated=False),
    OutcomeEvent(question_id="q", state="failed", reason="query", stage="running", attempts=3, queries_run=3),
    FeedbackEvent(question_id="q", rating="correct"),
])
def test_the_new_events_round_trip(tmp_path, event) -> None:
    store = AuditStore(tmp_path / "audit.sqlite")
    store.append(event)
    [back] = [s.event for s in store.read("q")]
    assert back == event and back.schema_version == EVENT_SCHEMA_VERSION == 8


def test_a_version_7_question_reads_back_with_the_new_fields_at_their_defaults(tmp_path) -> None:
    store = AuditStore(tmp_path / "audit.sqlite")
    store.append(QuestionEvent(question_id="seed", question="seed"))  # creates the table
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "INSERT INTO audit_events (question_id, attempt, event_type, schema_version, timestamp, data)"
            " VALUES ('old', 0, 'question', 7, '2026-12-01T10:00:00+00:00', ?)",
            (json.dumps({"question": "hi", "dataset_fingerprint": "abc"}),))
    [old] = [s.event for s in store.read("old")]
    assert isinstance(old, QuestionEvent) and old.schema_version == 7
    assert old.semantic_version is None and old.ir_version is None


def test_an_outcome_from_a_newer_version_is_kept_as_unknown(tmp_path) -> None:
    store = AuditStore(tmp_path / "audit.sqlite")
    store.append(QuestionEvent(question_id="seed", question="seed"))
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "INSERT INTO audit_events (question_id, attempt, event_type, schema_version, timestamp, data)"
            " VALUES ('new', 0, 'outcome', ?, '2026-12-01T10:00:00+00:00', ?)",
            (EVENT_SCHEMA_VERSION + 1, json.dumps({"state": "answered", "extra": 1})))
    [kept] = [s.event for s in store.read("new")]
    assert isinstance(kept, UnknownEvent) and kept.data["extra"] == 1
