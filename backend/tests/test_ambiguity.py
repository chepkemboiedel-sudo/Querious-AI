"""Issue #26 (TMP-16): the ambiguity check with schema-valid alternatives.

US-04, RC-20, DD-06, RISK-01; H1, H4, H7, H10, H13; AR-3, AR-11; POLICY P-2. Every test uses
the mock provider (AR-11); nothing touches the network.

The main case comes from live testing on the sample dataset: "What was total revenue by
region in 2025?" The sample has no revenue or region column (it has ``orders.amount`` and
``customers.city`` / ``customers.segment``), so the check must offer two or three meanings
the data can answer, before anything runs, and never one it cannot.
"""

from __future__ import annotations

import copy
import csv
import datetime as dt
import io
import json
import time
from pathlib import Path

import pytest

from app.audit.events import AuditStore
from app.llm.mock import MockProvider
from app.llm.provider import ProviderError
from app.pipeline import ambiguity, loader
from app.pipeline.ambiguity import (
    MAX_ALTERNATIVES,
    PROMPT_VERSION,
    AmbiguityOutputError,
    Interpretation,
    build_prompt,
    check_ambiguity,
    response_json_schema,
    revalidate,
)
from app.pipeline.question import REASONS, Clarification, continue_question, run_question

QUESTION = "What was total revenue by region in 2025?"
TODAY = dt.date(2026, 12, 10)
SAMPLE_DATA = Path(loader.__file__).parent / "sample_data"

YEAR_2025 = {"kind": "between", "column": {"table": "orders", "column": "order_date"},
             "low": "2025-01-01", "high": "2025-12-31"}
TOTAL_AMOUNT = {"kind": "aggregate", "function": "sum",
                "column": {"table": "orders", "column": "amount"}, "alias": "total amount"}


def alternative(group_column: str, *, measure=TOTAL_AMOUNT, period=YEAR_2025,
                joins=("orders_to_customers",), group_table: str = "customers") -> dict:
    return {"source_table": "orders", "joins": list(joins), "measure": copy.deepcopy(measure),
            "group_by": [{"table": group_table, "column": group_column}],
            "time_period": copy.deepcopy(period)}


BY_CITY = alternative("city")
BY_SEGMENT = alternative("segment")
BY_REGION = alternative("region")  # no such column: must never be shown
AMBIGUOUS = {"ambiguous": True, "alternatives": [BY_CITY, BY_SEGMENT, BY_REGION]}
CLEAR = {"ambiguous": False, "alternatives": []}

# The plan the planner drafts once the user chose "by city".
PLAN_BY_CITY = {
    "ir_version": 1, "source_table": "orders", "joins": ["orders_to_customers"],
    "aggregations": [TOTAL_AMOUNT], "filters": [YEAR_2025],
    "group_by": [{"table": "customers", "column": "city"}],
}
# The plan for "by segment" (alternative 2): the High check chosen_meaning (#33) refuses a plan
# that drifts from the chosen meaning.
PLAN_BY_SEGMENT = {**PLAN_BY_CITY, "group_by": [{"table": "customers", "column": "segment"}]}


@pytest.fixture
def sample():
    loader.load_sample()
    return loader.active_dataset().tables, loader.active_semantic_layer()


def check(answer: dict, sample) -> ambiguity.AmbiguityCheck:
    tables, layer = sample
    return check_ambiguity(QUESTION, tables, layer, MockProvider([answer]), today=TODAY)


def event_types(question_id: str) -> list[str]:
    return [s.event.event_type for s in AuditStore().read(question_id)]


# --- clear and ambiguous questions (US-04, H7) --------------------------------------------

def test_clear_question_has_no_alternatives(sample) -> None:
    result = check(CLEAR, sample)
    assert result.ambiguous is False and result.model_flagged is False and result.alternatives == ()
    assert (result.model, result.prompt_version) == ("mock", PROMPT_VERSION)


def test_revenue_by_region_offers_schema_valid_meanings_and_never_the_invalid_one(sample) -> None:
    result = check(AMBIGUOUS, sample)
    assert result.ambiguous is True and result.model_flagged is True
    assert [a.id for a in result.alternatives] == [1, 2]
    shown = [a.interpretation.model_dump(mode="json") for a in result.alternatives]
    assert [s["group_by"][0]["column"] for s in shown] == ["city", "segment"]
    # The "region" meaning was dropped, with its reason recorded for the audit log.
    assert [r["index"] for r in result.rejected] == [2]
    assert result.rejected[0]["issues"][0]["code"] == "unknown_column"


def test_each_alternative_states_its_measure_grouping_and_time_period(sample) -> None:
    city, segment = check(AMBIGUOUS, sample).alternatives
    assert city.text.measure == "The total of amount (orders)"
    assert city.text.grouping == "city (customers)"
    assert city.text.time_period == "order_date (orders) is between '2025-01-01' and '2025-12-31'"
    assert segment.text.grouping == "segment (customers)"


def test_relative_time_period_is_described_with_its_resolved_dates(sample) -> None:
    last_quarter = {"kind": "relative_date", "column": {"table": "orders", "column": "order_date"},
                    "last": 3, "unit": "month"}
    result = check({"ambiguous": True, "alternatives": [
        alternative("city"), alternative("city", period=last_quarter)]}, sample)
    assert result.alternatives[1].text.time_period == (
        "order_date (orders) is in the last 3 months, from 10 September 2026 to 10 December 2026")


def test_descriptions_are_templated_not_model_text(sample) -> None:
    # H1, H9: the model's answer has no field for text, and extra fields are refused.
    with_text = dict(BY_CITY, description="Total revenue per region, as the model says")
    result = check({"ambiguous": True, "alternatives": [with_text, BY_SEGMENT, BY_CITY]}, sample)
    assert [r["index"] for r in result.rejected] == [0]
    assert result.rejected[0]["issues"][0]["field"] == "description"
    assert "description" not in Interpretation.model_fields


def test_at_most_three_alternatives_are_shown(sample) -> None:
    status = alternative("status", group_table="orders", joins=())
    category = alternative("category", group_table="orders", joins=())
    result = check({"ambiguous": True, "alternatives": [BY_CITY, BY_SEGMENT, status, category]}, sample)
    assert len(result.alternatives) == MAX_ALTERNATIVES == 3
    assert response_json_schema()["properties"]["alternatives"]["maxItems"] == 3


# --- every alternative is checked; an invalid one is never shown (RC-20) ------------------

INVALID = {
    "unknown_column": alternative("region"),
    "text_measure": alternative("city", measure={
        "kind": "aggregate", "function": "sum", "column": {"table": "customers", "column": "city"},
        "alias": "total"}),
    "undeclared_join": alternative("city", joins=("orders_to_cities",)),
    "missing_join": alternative("city", joins=()),
    "undeclared_term": alternative("city", measure={"kind": "term", "name": "revenue", "alias": "revenue"}),
    "undeclared_metric": alternative("city", measure={"kind": "metric", "name": "revenue", "alias": "revenue"}),
    "period_not_a_date": alternative("city", period={
        "kind": "between", "column": {"table": "orders", "column": "status"}, "low": "a", "high": "b"}),
    "period_not_iso": alternative("city", period=dict(YEAR_2025, low="Jan 2025")),
    "not_a_shape": {"source_table": "orders", "group_by": "city"},
    "sql_text": dict(BY_CITY, sql="SELECT SUM(amount) FROM orders"),
}


@pytest.mark.parametrize("case", sorted(INVALID))
def test_invalid_alternative_is_never_shown(sample, case) -> None:
    result = check({"ambiguous": True, "alternatives": [BY_CITY, INVALID[case], BY_SEGMENT]}, sample)
    assert result.ambiguous is True
    shown = [a.interpretation.model_dump(mode="json") for a in result.alternatives]
    assert len(shown) == 2 and all(s["group_by"][0]["column"] in ("city", "segment") for s in shown)
    assert [r["index"] for r in result.rejected] == [1] and result.rejected[0]["issues"]


def test_the_same_meaning_twice_is_shown_once(sample) -> None:
    result = check({"ambiguous": True, "alternatives": [BY_CITY, copy.deepcopy(BY_CITY), BY_SEGMENT]},
                   sample)
    assert len(result.alternatives) == 2
    assert result.rejected[0]["issues"][0]["code"] == "duplicate"


def test_fewer_than_two_valid_meanings_is_not_offered_as_a_choice(sample) -> None:
    # One meaning the data can answer is not "more than one meaning": nothing to choose (H7).
    result = check({"ambiguous": True, "alternatives": [BY_CITY, BY_REGION]}, sample)
    assert result.ambiguous is False and result.alternatives == ()
    assert result.model_flagged is True  # what the model said is kept for US-13
    assert len(result.rejected) == 1


def test_malformed_answer_raises(sample) -> None:
    with pytest.raises(AmbiguityOutputError):
        check({"alternatives": []}, sample)
    with pytest.raises(AmbiguityOutputError):
        check({"ambiguous": "yes", "alternatives": []}, sample)


def test_revalidate_returns_issues_for_a_meaning_that_no_longer_fits(sample) -> None:
    tables, layer = sample
    assert revalidate(Interpretation.model_validate(BY_CITY), tables, layer, today=TODAY) == []
    issues = revalidate(Interpretation.model_validate(BY_REGION), tables, layer, today=TODAY)
    assert issues and issues[0]["code"] == "unknown_column"


# --- H4 / AR-3: only schema metadata, terms and the question reach the model ---------------

def test_check_calls_the_model_once_through_the_provider_interface(sample) -> None:
    tables, layer = sample
    mock = MockProvider([AMBIGUOUS])
    check_ambiguity(QUESTION, tables, layer, mock, today=TODAY)
    assert len(mock.calls) == 1
    assert mock.calls[0].schema == response_json_schema()


def test_required_h4_payload_has_only_schema_terms_and_question(sample) -> None:
    tables, layer = sample
    mock = MockProvider([AMBIGUOUS])
    check_ambiguity(QUESTION, tables, layer, mock, today=TODAY)
    prompt = mock.calls[0].prompt
    sent = prompt + "\n" + json.dumps(mock.calls[0].schema, ensure_ascii=False)
    context = json.loads(prompt[prompt.index("\n\n{") + 2:])
    assert set(context) == {"schema", "semantic_layer", "question"}
    assert context["question"] == QUESTION
    assert context["semantic_layer"]["terms"][0]["name"] == "active customer"

    values: set[str] = set()
    for path in SAMPLE_DATA.glob("*.csv"):
        with path.open(encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                values.update(v for v in row.values() if not v.isdigit())
    assert len(values) > 50
    assert sorted(v for v in values if v in sent) == []
    assert "row_count" not in sent and "examples" not in sent


def test_payload_has_no_canary_values_from_an_upload() -> None:
    loader.load_csv_upload(io.BytesIO(b"Ref,Customer Note,Amount (USD)\n"
                                      b"ZQX-CANARY-7731,Mrs Canary Wexley,98765.4321\n"), "notes.csv")
    tables, layer = loader.active_dataset().tables, loader.active_semantic_layer()
    mock = MockProvider([CLEAR])
    check_ambiguity("What is the total Amount (USD)?", tables, layer, mock, today=TODAY)
    sent = mock.calls[0].prompt
    for canary in ("CANARY", "Wexley", "98765", "7731"):
        assert canary not in sent
    assert "Amount (USD)" in sent


def test_prompt_is_deterministic(sample) -> None:
    tables, layer = sample
    assert build_prompt(QUESTION, tables, layer) == build_prompt(QUESTION, tables, layer)


# --- the pipeline: nothing runs before a selection (H7, RC-20) ----------------------------

def test_spy_zero_executions_before_a_selection(sample, execution_spy) -> None:
    mock = MockProvider([AMBIGUOUS])
    outcome = run_question("q-amb", QUESTION, mock, today=TODAY)
    assert outcome.clarification is not None and outcome.answer is None and outcome.failure is None
    assert len(outcome.clarification.alternatives) == 2
    assert outcome.stages == ["understanding"]
    assert len(mock.calls) == 1  # only the ambiguity check; nothing was planned
    assert event_types("q-amb") == ["question", "clarification", "outcome"]  # outcome: clarify (#37)
    execution_spy.assert_nothing_ran()


def test_clarification_event_records_shown_and_dropped_alternatives(sample) -> None:
    run_question("q-rec", QUESTION, MockProvider([AMBIGUOUS]), today=TODAY)
    event = AuditStore().read("q-rec")[1].event
    assert event.ambiguous is True and event.model_flagged is True and event.model == "mock" and event.prompt_version == PROMPT_VERSION
    assert [a["id"] for a in event.alternatives] == [1, 2]
    assert event.alternatives[0]["grouping"] == "city (customers)"
    assert event.rejected[0]["issues"][0]["code"] == "unknown_column"


def test_selection_is_recorded_revalidated_and_planned_with(sample, execution_spy) -> None:
    mock = MockProvider([AMBIGUOUS, PLAN_BY_CITY])
    first = run_question("q-pick", QUESTION, mock, today=TODAY)
    execution_spy.assert_nothing_ran()

    outcome = continue_question("q-pick", QUESTION, first.clarification, 1, mock, today=TODAY)
    assert outcome.answer is not None and outcome.answer.status == "answered"
    assert event_types("q-pick") == ["question", "clarification", "outcome", "clarification_choice", "plan_attempt",
                                     "capability", "risk_classification", "compiled_query", "execution"] + ["check_result"] * 10 + ["provenance", "trust_assessment", "answer", "attempt_outcome", "outcome"]  # 3 base + 4 Medium + 3 High; provenance (#35); trust (#34); #37
    choice = AuditStore().read("q-pick")[3].event
    assert choice.choice == 1 and choice.valid is True and choice.issues == []
    assert choice.interpretation == Interpretation.model_validate(BY_CITY).model_dump(mode="json")
    # The planner was told which meaning the user chose.
    context = json.loads(mock.calls[1].prompt[mock.calls[1].prompt.index("\n\n{") + 2:])
    assert context["interpretation"] == choice.interpretation
    purposes = [purpose for purpose, _ in execution_spy.statements]
    # One answer SELECT; the rest are the checks' helper SELECTs (row_multiplication, the Medium
    # checks, #32, and the High checks, #33).
    assert purposes[0] == "answer" and purposes.count("answer") == 1 and set(purposes) == {"answer", "helper"}


def test_none_of_these_runs_nothing(sample, execution_spy) -> None:
    mock = MockProvider([AMBIGUOUS])
    first = run_question("q-none", QUESTION, mock, today=TODAY)
    outcome = continue_question("q-none", QUESTION, first.clarification, None, mock, today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "rephrase"
    assert outcome.failure.message == REASONS["rephrase"]
    assert len(mock.calls) == 1
    assert event_types("q-none")[-2:] == ["clarification_choice", "outcome"]
    assert AuditStore().read("q-none")[-2].event.choice is None
    execution_spy.assert_nothing_ran()


def test_a_choice_that_fails_revalidation_runs_nothing(sample, execution_spy) -> None:
    first = run_question("q-stale", QUESTION, MockProvider([AMBIGUOUS]), today=TODAY)
    city = first.clarification.alternatives[0]
    broken = type(city)(city.id, Interpretation.model_validate(BY_REGION), city.text)
    stale = Clarification((broken,), first.clarification.dataset_fingerprint)
    mock = MockProvider([PLAN_BY_CITY])
    outcome = continue_question("q-stale", QUESTION, stale, 1, mock, today=TODAY)
    assert outcome.failure.reason == "choice_invalid" and mock.calls == []
    choice = AuditStore().read("q-stale")[3].event
    assert choice.valid is False and choice.issues[0]["code"] == "unknown_column"
    execution_spy.assert_nothing_ran()


def test_a_choice_for_a_replaced_dataset_runs_nothing(sample, execution_spy) -> None:
    first = run_question("q-swap", QUESTION, MockProvider([AMBIGUOUS]), today=TODAY)
    loader.load_csv_upload(io.BytesIO(b"a,b\n1,2\n"), "plain.csv")
    execution_spy.statements.clear()
    execution_spy.connections.clear()
    mock = MockProvider([PLAN_BY_CITY])
    outcome = continue_question("q-swap", QUESTION, first.clarification, 1, mock, today=TODAY)
    assert outcome.failure.reason == "choice_invalid" and mock.calls == []
    assert AuditStore().read("q-swap")[-3].event.issues[0]["code"] == "dataset_changed"
    execution_spy.assert_nothing_ran()


def test_an_id_that_was_not_offered_is_refused(sample) -> None:
    first = run_question("q-bad-id", QUESTION, MockProvider([AMBIGUOUS]), today=TODAY)
    with pytest.raises(ValueError):
        continue_question("q-bad-id", QUESTION, first.clarification, 7, MockProvider([]), today=TODAY)


def test_malformed_ambiguity_answer_fails_honestly_and_runs_nothing(sample, execution_spy) -> None:
    outcome = run_question("q-mal", QUESTION, MockProvider([{"maybe": True}]), today=TODAY)
    assert outcome.failure.reason == "ambiguity" and outcome.failure.stage == "understanding"
    assert event_types("q-mal") == ["question", "error", "outcome"]
    execution_spy.assert_nothing_ran()


def test_provider_failure_in_the_check_runs_nothing(sample, execution_spy) -> None:
    outcome = run_question("q-down", QUESTION, MockProvider([ProviderError("timeout", "slow")]), today=TODAY)
    assert outcome.failure.reason == "service_unavailable" and outcome.failure.stage == "understanding"
    execution_spy.assert_nothing_ran()


# --- the question API returns the alternatives and accepts the selection ------------------

@pytest.fixture
def api_mock(client):
    from app.api import questions as api

    mock = MockProvider(model_name="mock-model")
    client.app.dependency_overrides[api.get_provider_factory] = lambda: (lambda: mock)
    yield mock
    client.app.dependency_overrides.clear()


def ask(client, text: str = QUESTION) -> str:
    response = client.post("/questions", json={"question": text})
    assert response.status_code == 202
    return response.json()["question_id"]


def settle(client, question_id: str, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/questions/{question_id}").json()
        if body["state"] != "working":
            return body
        time.sleep(0.02)
    raise AssertionError("the run did not settle")


def test_api_returns_alternatives_then_accepts_the_selection(client, sample, api_mock, execution_spy) -> None:
    api_mock.add_response(AMBIGUOUS)
    api_mock.add_response(PLAN_BY_SEGMENT)
    question_id = ask(client)
    body = settle(client, question_id)
    assert body["state"] == "clarify" and body["stage"] == "understanding"
    assert [a["id"] for a in body["alternatives"]] == [1, 2]
    assert set(body["alternatives"][0]) == {"id", "measure", "grouping", "time_period"}
    assert "sql" not in json.dumps(body).lower() and "region" not in json.dumps(body)
    execution_spy.assert_nothing_ran()

    response = client.post(f"/questions/{question_id}/selection", json={"alternative_id": 2})
    assert response.status_code == 202
    final = settle(client, question_id)
    assert final["state"] == "done" and final["answer"]["status"] == "answered"
    events = client.get(f"/questions/{question_id}/events").json()["events"]
    assert [e["event_type"] for e in events][:4] == ["question", "clarification", "outcome", "clarification_choice"]
    assert events[3]["choice"] == 2


def test_api_none_of_these_runs_nothing(client, sample, api_mock, execution_spy) -> None:
    api_mock.add_response(AMBIGUOUS)
    question_id = ask(client)
    settle(client, question_id)
    assert client.post(f"/questions/{question_id}/selection", json={"alternative_id": None}).status_code == 202
    final = settle(client, question_id)
    assert final["state"] == "failed" and final["failure"]["reason"] == "rephrase"
    execution_spy.assert_nothing_ran()


def test_api_selection_is_accepted_once_and_only_when_waiting(client, sample, api_mock) -> None:
    api_mock.add_response(AMBIGUOUS)
    question_id = ask(client)
    settle(client, question_id)
    assert client.post(f"/questions/{question_id}/selection", json={"alternative_id": 9}).status_code == 422
    assert client.post(f"/questions/{question_id}/selection", json={"alternative_id": None}).status_code == 202
    settle(client, question_id)
    assert client.post(f"/questions/{question_id}/selection", json={"alternative_id": 1}).status_code == 409
    assert client.post("/questions/nope/selection", json={"alternative_id": 1}).status_code == 404


def test_api_clear_question_is_not_waiting_for_a_choice(client, sample, api_mock) -> None:
    api_mock.add_response(CLEAR)
    api_mock.add_response(PLAN_BY_CITY)
    question_id = ask(client, "What was the total amount by city in 2025?")
    assert settle(client, question_id)["state"] == "done"
    assert client.post(f"/questions/{question_id}/selection", json={"alternative_id": 1}).status_code == 409


def test_model_flag_is_recorded_when_no_choice_is_offered(sample) -> None:
    # The model flagged ambiguity but only one valid meaning remained: the user is not asked,
    # and the audit log still shows what the model said (US-13; owner decision on #26).
    run_question("q-flag", QUESTION, MockProvider([{"ambiguous": True, "alternatives": [BY_CITY, BY_REGION]},
                                                   PLAN_BY_CITY]), today=TODAY)
    event = AuditStore().read("q-flag")[1].event
    assert (event.ambiguous, event.model_flagged, event.alternatives) == (False, True, [])
    assert len(event.rejected) == 1


def test_api_status_reads_the_run_under_the_selection_lock(client, sample, api_mock) -> None:
    # The selection race (#26 review): status() must not read a run while select() resets it.
    import threading

    from app.api import questions as api

    api_mock.add_response(AMBIGUOUS)
    question_id = ask(client)
    settle(client, question_id)
    result: dict = {}
    poll = threading.Thread(target=lambda: result.update(client.get(f"/questions/{question_id}").json()))
    with api._lock:  # as select() holds it while it resets the run
        poll.start()
        poll.join(0.5)
        assert poll.is_alive()  # the poll waits for the lock
    poll.join(10)
    assert result["state"] == "clarify"


def test_api_selection_clears_done_before_the_outcome(client, sample, api_mock) -> None:
    from app.api import questions as api

    api_mock.add_response(AMBIGUOUS)
    question_id = ask(client)
    settle(client, question_id)
    run = api._runs[question_id]
    seen: list[tuple[bool, bool]] = []

    class Spy(type(run.done)):
        def clear(self) -> None:
            seen.append((self.is_set(), run.outcome is not None))
            super().clear()

    spy = Spy()
    spy.set()
    run.done = spy
    assert client.post(f"/questions/{question_id}/selection", json={"alternative_id": None}).status_code == 202
    assert seen == [(True, True)]  # "done" was cleared while the old outcome was still there
    assert settle(client, question_id)["failure"]["reason"] == "rephrase"
