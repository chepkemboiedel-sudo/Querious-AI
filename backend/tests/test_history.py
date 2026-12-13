"""Issue #39 (TMP-30): question history and reopen, read only from the audit log.

US-08, RC-09, RC-22; H10, H12; AR-7, AR-9; POLICY P-7, D-4, D-6. Every test uses the scripted mock
provider (AR-11) and its own data folder, so ``audit.sqlite`` is a real file per test.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from app.audit.events import AuditStore, FeedbackEvent
from app.llm.mock import MockProvider
from app.pipeline import loader

FIXTURES = Path(__file__).parent / "fixtures"
PLAN = json.loads((FIXTURES / "planner" / "valid_active_customers_by_city.json").read_text(encoding="utf-8"))
UNKNOWN_COLUMN = {**PLAN, "columns": [{"table": "customers", "column": "region"}],
                  "group_by": [{"table": "customers", "column": "region"}]}
CLEAR = {"ambiguous": False, "alternatives": []}
_YEAR = {"kind": "between", "column": {"table": "orders", "column": "order_date"},
         "low": "2025-01-01", "high": "2025-12-31"}
_TOTAL = {"kind": "aggregate", "function": "sum", "column": {"table": "orders", "column": "amount"},
          "alias": "total amount"}
AMBIGUOUS = {"ambiguous": True, "alternatives": [
    {"source_table": "orders", "joins": ["orders_to_customers"], "measure": _TOTAL,
     "group_by": [{"table": "customers", "column": column}], "time_period": _YEAR}
    for column in ("city", "segment")]}


@pytest.fixture
def api(client):
    from app.api import questions as api_module

    loader.load_sample()
    mock = MockProvider([])
    client.app.dependency_overrides[api_module.get_provider_factory] = lambda: (lambda: mock)
    yield client, mock, mock, api_module
    client.app.dependency_overrides.clear()
    with api_module._lock:
        api_module._runs.clear()


def wait(client, question_id: str) -> dict:
    deadline = time.monotonic() + 20
    while (body := client.get(f"/questions/{question_id}").json())["state"] == "working":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return body


def ask(client, mock, text: str, *responses) -> tuple[str, dict]:
    for response in responses:
        mock.add_response(response)
    question_id = client.post("/questions", json={"question": text}).json()["question_id"]
    return question_id, wait(client, question_id)


def restart(api_module) -> None:
    """As after closing and reopening the app: the in-memory runs are gone, the file stays."""
    with api_module._lock:
        api_module._runs.clear()


def rows_by_id(client) -> dict[str, dict]:
    return {r["question_id"]: r for r in client.get("/history").json()["questions"]}


# --- History survives a restart (US-08) --------------------------------------------------------

def test_questions_appear_in_history_after_a_restart(api, data_dir) -> None:
    client, script, _, api_module = api
    answered, _ = ask(client, script, "Which cities have active customers?", CLEAR, PLAN)
    failed, _ = ask(client, script, "Which regions?", CLEAR, UNKNOWN_COLUMN, UNKNOWN_COLUMN, UNKNOWN_COLUMN)
    restart(api_module)
    assert (data_dir / "audit.sqlite").is_file() or AuditStore().path.is_file()
    rows = rows_by_id(client)
    assert set(rows) >= {answered, failed}
    assert rows[answered]["question"] == "Which cities have active customers?"
    assert list(rows)[0] == failed  # newest first


def test_each_row_shows_status_support_clarification_and_rating(api) -> None:
    client, script, _, api_module = api
    answered, _ = ask(client, script, "Which cities have active customers?", CLEAR, PLAN)
    failed, _ = ask(client, script, "Which regions?", CLEAR, UNKNOWN_COLUMN, UNKNOWN_COLUMN, UNKNOWN_COLUMN)
    clarified, offered = ask(client, script, "Revenue by area in 2025", AMBIGUOUS)
    assert offered["state"] == "clarify"
    chosen = offered["alternatives"][1]
    for _ in range(3):
        script.add_response(PLAN)
    client.post(f"/questions/{clarified}/selection", json={"alternative_id": chosen["id"]})
    wait(client, clarified)
    AuditStore().append(FeedbackEvent(question_id=answered, rating="correct"))
    restart(api_module)

    rows = rows_by_id(client)
    assert rows[answered]["status"] == "Answered" and rows[answered]["support"] == "High"
    assert rows[answered]["clarified"] is None
    assert (rows[answered]["rating"], rows[answered]["rating_label"]) == ("correct", "Rated correct")
    assert rows[failed]["status"] == "No answer" and rows[failed]["support"] in (None, "Not available")
    assert rows[failed]["rating_label"] == "Not rated"
    assert rows[clarified]["clarified"] == " · ".join(
        chosen[k] for k in ("measure", "grouping", "time_period") if chosen[k])


def test_the_latest_rating_counts(api) -> None:
    client, script, _, _ = api
    answered, _ = ask(client, script, "Which cities have active customers?", CLEAR, PLAN)
    store = AuditStore()
    store.append(FeedbackEvent(question_id=answered, rating="correct"))
    store.append(FeedbackEvent(question_id=answered, rating="incorrect"))
    assert rows_by_id(client)[answered]["rating_label"] == "Flagged an issue"


def test_a_question_left_waiting_for_a_choice_has_no_result(api) -> None:
    client, script, _, api_module = api
    question_id, body = ask(client, script, "Top cities", AMBIGUOUS)
    assert body["state"] == "clarify"
    restart(api_module)
    assert rows_by_id(client)[question_id]["status"] == "Waiting for a choice"
    assert client.get(f"/history/{question_id}").json()["status"] is None


# --- Reopen: the original answer, evidence and replay, nothing rerun (P-7) -----------------------

def test_reopening_shows_the_original_answer_evidence_and_replay(api) -> None:
    client, script, _, api_module = api
    question_id, live = ask(client, script, "Which cities?", CLEAR, UNKNOWN_COLUMN, PLAN)
    live_evidence = client.get(f"/questions/{question_id}/evidence").json()
    live_replay = client.get(f"/questions/{question_id}/replay").json()
    restart(api_module)

    reopened = client.get(f"/history/{question_id}").json()
    assert reopened["status"] == live  # the answer exactly as it was shown
    assert client.get(f"/questions/{question_id}/evidence").json() == live_evidence
    assert client.get(f"/questions/{question_id}/replay").json() == live_replay
    assert live_replay["replay"]["total"] == 2


def test_reopening_a_failed_question_shows_the_same_failure(api) -> None:
    client, script, _, api_module = api
    question_id, live = ask(client, script, "Which regions?", CLEAR, UNKNOWN_COLUMN, UNKNOWN_COLUMN, UNKNOWN_COLUMN)
    restart(api_module)
    reopened = client.get(f"/history/{question_id}").json()["status"]
    assert reopened == live
    assert "answer" not in reopened  # no number on failure (H5)


def test_reopen_runs_nothing_and_calls_no_model(api, execution_spy) -> None:
    client, script, mock, api_module = api
    question_id, _ = ask(client, script, "Which cities?", CLEAR, UNKNOWN_COLUMN, PLAN)
    restart(api_module)
    calls = len(mock.calls)
    execution_spy.statements.clear()
    execution_spy.connections.clear()
    client.get("/history")
    client.get(f"/history/{question_id}")
    client.get(f"/questions/{question_id}/evidence")
    client.get(f"/questions/{question_id}/replay")
    execution_spy.assert_nothing_ran()  # zero executions
    assert len(mock.calls) == calls  # zero model calls


def test_an_unknown_question_is_404(api) -> None:
    client, _, _, _ = api
    assert client.get("/history/nope").status_code == 404
    assert client.get("/questions/nope/evidence").status_code == 404


# --- Change dataset keeps each answer's fingerprint (D-6) ----------------------------------------

def test_old_answers_keep_the_fingerprint_of_the_dataset_they_used(api) -> None:
    from conftest import upload

    client, script, _, _ = api
    old, _ = ask(client, script, "Which cities have active customers?", CLEAR, PLAN)
    old_print = rows_by_id(client)[old]["dataset_fingerprint"]
    old_evidence = client.get(f"/questions/{old}/evidence").json()
    assert upload(client, "items.csv", b"item,price\npen,2\ncup,5\n").status_code == 200  # Change dataset
    rows = rows_by_id(client)
    assert rows[old]["dataset_fingerprint"] == old_print
    assert client.get(f"/questions/{old}/evidence").json() == old_evidence
    new_print = client.get("/datasets/active").json()["dataset"]["fingerprint"]
    assert new_print != old_print


# --- No clear-history route (D-4) ----------------------------------------------------------------

@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_history_is_read_only(api, method) -> None:
    client, _, _, _ = api
    assert getattr(client, method)("/history").status_code == 405
    assert getattr(client, method)("/history/x").status_code == 405
