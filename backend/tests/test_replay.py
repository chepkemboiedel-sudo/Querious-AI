"""Issue #38 (TMP-29): the correction replay, built only from audit events.

US-06, RC-22; H5, H6, H10; AR-7. Every test uses the scripted mock provider (AR-11).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from app.audit.events import AuditStore
from app.llm.mock import MockProvider
from app.pipeline import loader, question
from app.pipeline.executor import QueryDatabaseError
from app.pipeline.replay import LABELS, NOTE, build_replay
from app.pipeline.question import run_question

FIXTURES = Path(__file__).parent / "fixtures"
PLAN = json.loads((FIXTURES / "planner" / "valid_active_customers_by_city.json").read_text(encoding="utf-8"))
UNKNOWN_COLUMN = {**PLAN, "columns": [{"table": "customers", "column": "region"}],
                  "group_by": [{"table": "customers", "column": "region"}]}
BY_CATEGORY = {"ir_version": 1, "source_table": "orders",
               "aggregations": [{"kind": "aggregate", "function": "sum",
                                 "column": {"table": "orders", "column": "amount"}, "alias": "total"}],
               "group_by": [{"table": "orders", "column": "category"}]}
CLEAR = {"ambiguous": False, "alternatives": []}


@pytest.fixture
def sample() -> None:
    loader.load_sample()


def replay_of(question_id: str) -> dict:
    return build_replay(AuditStore().read(question_id))


# --- what each attempt shows ------------------------------------------------------------------

def test_a_corrected_question_replays_both_attempts(sample) -> None:
    run_question("q-cor", "Which cities?", MockProvider([CLEAR, UNKNOWN_COLUMN, PLAN]))
    replay = replay_of("q-cor")
    assert replay["total"] == 2 and replay["note"] == NOTE
    first, second = replay["attempts"]
    assert (first["attempt"], first["stage_label"], first["outcome"]) == (1, "Validation", "Not executed")
    assert "region" in first["error"] and first["sql"] is None  # nothing reached the database
    assert (second["attempt"], second["outcome"]) == (2, "Answer released")
    assert second["error"] is None and second["sql"].upper().startswith("SELECT")
    assert any(change.startswith("group by: ") and "customers.region" in change and "customers.city" in change
               for change in second["plan_change"])
    assert replay["outcome"] == {"state": "answered", "text": "Answer released"}


def test_a_failed_check_is_executed_but_failed_checks_with_its_sql(sample, monkeypatch) -> None:
    from app.pipeline.checks import CheckOutcome

    calls = {"n": 0}
    real = question.RESULT_CHECKS

    def fail_first(validated, compiled, result):
        calls["n"] += 1
        outcomes = list(real(validated, compiled, result))
        if calls["n"] == 1:
            outcomes[0] = CheckOutcome(outcomes[0].check, "failed", "forced", outcomes[0].config_version)
        return outcomes

    monkeypatch.setattr(question, "RESULT_CHECKS", fail_first)
    run_question("q-chk", "Total by category", MockProvider([CLEAR, BY_CATEGORY, BY_CATEGORY]))
    first, second = replay_of("q-chk")["attempts"]
    assert first["outcome"] == "Executed but failed checks" and first["failed_checks"]
    assert first["sql"] is not None  # it ran, so its SQL is shown
    assert second["plan_change"] == ["The plan did not change."]


def test_a_database_error_shows_its_sql_and_no_value_or_number(sample, monkeypatch) -> None:
    real, pending = question.run_select, [QueryDatabaseError(
        "ConversionException", "Could not convert string 'Westbrook' to INT32 at row 4711")]

    def run(sql, **kwargs):
        if pending:
            raise pending.pop(0)
        return real(sql, **kwargs)

    monkeypatch.setattr(question, "run_select", run)
    run_question("q-db", "Total by category", MockProvider([CLEAR, BY_CATEGORY, BY_CATEGORY]))
    first = replay_of("q-db")["attempts"][0]
    assert first["label"] == "executed_failed_checks" and first["sql"] is not None
    assert "Westbrook" not in first["error"] and "4711" not in first["error"]


def test_a_question_that_failed_every_attempt(sample) -> None:
    run_question("q-fail", "Which regions?", MockProvider([CLEAR] + [UNKNOWN_COLUMN] * 3))
    replay = replay_of("q-fail")
    assert [a["outcome"] for a in replay["attempts"]] == ["Not executed"] * 3
    assert replay["outcome"]["state"] == "failed"
    assert replay["attempts"][2]["plan_change"] == ["The plan did not change."]


def test_the_final_outcome_is_the_recorded_message(sample, monkeypatch) -> None:
    """Attempt 1 ran and failed its checks, attempts 2 and 3 were refused: the final text must not
    say that nothing was run (#30), because it is the recorded message."""
    from app.pipeline.checks import CheckOutcome

    real = question.RESULT_CHECKS

    def fail(validated, compiled, result):
        outcomes = list(real(validated, compiled, result))
        outcomes[0] = CheckOutcome(outcomes[0].check, "failed", "forced", outcomes[0].config_version)
        return outcomes

    monkeypatch.setattr(question, "RESULT_CHECKS", fail)
    run_question("q-mix", "Total by category", MockProvider([CLEAR, BY_CATEGORY, UNKNOWN_COLUMN, UNKNOWN_COLUMN]))
    replay = replay_of("q-mix")
    recorded = [s.event for s in AuditStore().read("q-mix") if s.event.event_type == "outcome"][-1]
    assert [a["label"] for a in replay["attempts"]] == ["executed_failed_checks", "not_executed", "not_executed"]
    assert replay["outcome"]["text"] == recorded.message
    assert "nothing was run" not in replay["outcome"]["text"]
    # each refused attempt speaks only for itself, after attempt 1 ran a query (#30)
    assert all("nothing was run" not in a["reason"] for a in replay["attempts"])
    assert replay["attempts"][1]["reason"].endswith("so this attempt ran no query.")


def test_a_failed_executed_attempt_shows_no_result_value(sample, monkeypatch) -> None:
    from app.pipeline.checks import CheckOutcome
    from app.pipeline.executor import run_select

    real = question.RESULT_CHECKS

    def fail(validated, compiled, result):
        outcomes = list(real(validated, compiled, result))
        outcomes[0] = CheckOutcome(outcomes[0].check, "failed", "forced", outcomes[0].config_version)
        return outcomes

    monkeypatch.setattr(question, "RESULT_CHECKS", fail)
    run_question("q-val", "Total by category", MockProvider([CLEAR] + [BY_CATEGORY] * 3))
    replay = replay_of("q-val")
    assert all(a["label"] == "executed_failed_checks" for a in replay["attempts"])
    text = json.dumps(replay)
    sql = replay["attempts"][0]["sql"]
    for category, total in run_select(sql).rows:  # the values that query returned
        assert f"{float(total):.2f}" not in text and str(total) not in text
        assert category not in text


def test_a_compiled_query_that_never_ran_shows_no_sql(sample, monkeypatch) -> None:
    """The safety gate refused the compiled query: it reached no data, so no SQL is shown."""
    from app.pipeline.executor import UnsafeSQLError

    def refuse(sql, **kwargs):
        raise UnsafeSQLError("refused")

    monkeypatch.setattr(question, "run_select", refuse)
    run_question("q-gate", "Total by category", MockProvider([CLEAR] + [BY_CATEGORY] * 3))
    attempts = replay_of("q-gate")["attempts"]
    assert attempts and all(a["sql"] is None and a["label"] == "not_executed" for a in attempts)


def test_an_early_rejection_has_no_attempts(sample) -> None:
    run_question("q-early", "Why did sales drop?", MockProvider([]))
    replay = replay_of("q-early")
    assert replay["attempts"] == [] and replay["outcome"]["state"] == "failed"


def test_every_attempt_has_one_of_the_three_labels(sample) -> None:
    run_question("q-lab", "Which cities?", MockProvider([CLEAR, UNKNOWN_COLUMN, PLAN]))
    assert {a["outcome"] for a in replay_of("q-lab")["attempts"]} <= set(LABELS.values())


def test_failed_attempts_never_show_a_result(sample) -> None:
    outcome = run_question("q-rows", "Total by category", MockProvider([CLEAR, UNKNOWN_COLUMN, BY_CATEGORY]))
    text = json.dumps(replay_of("q-rows"))
    assert all("rows" not in a for a in replay_of("q-rows")["attempts"])
    for row in outcome.answer.rows:
        assert f'"{row[0]}"' not in text  # no result value anywhere in the replay


# --- a view of the record, never a new run -------------------------------------------------------

@pytest.fixture
def api(client):
    from app.api import questions as api_module

    mock = MockProvider([CLEAR, UNKNOWN_COLUMN, PLAN])
    client.app.dependency_overrides[api_module.get_provider_factory] = lambda: (lambda: mock)
    yield client, mock, api_module
    client.app.dependency_overrides.clear()


def _ask(client) -> str:
    question_id = client.post("/questions", json={"question": "Which cities?"}).json()["question_id"]
    deadline = time.monotonic() + 20
    while client.get(f"/questions/{question_id}").json()["state"] == "working":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return question_id


def test_replay_runs_nothing_and_calls_no_model(api, sample, execution_spy) -> None:
    client, mock, _ = api
    question_id = _ask(client)
    calls = len(mock.calls)
    execution_spy.statements.clear()
    execution_spy.connections.clear()
    body = client.get(f"/questions/{question_id}/replay").json()
    assert body["replay"]["total"] == 2
    execution_spy.assert_nothing_ran()  # zero executions
    assert len(mock.calls) == calls  # zero model calls


def test_the_replay_is_identical_when_reopened_after_a_restart(api, sample) -> None:
    client, _, api_module = api
    question_id = _ask(client)
    first = client.get(f"/questions/{question_id}/replay").json()
    with api_module._lock:
        api_module._runs.clear()  # as after a restart: only the audit log is left
    assert client.get(f"/questions/{question_id}/replay").json() == first


def test_replay_waits_for_the_run_and_unknown_ids_are_404(api, sample, monkeypatch) -> None:
    import threading

    client, _, _ = api
    release, reached = threading.Event(), threading.Event()
    real = question.run_select

    def held(sql, **kwargs):
        reached.set()
        assert release.wait(10)
        return real(sql, **kwargs)

    monkeypatch.setattr(question, "run_select", held)
    question_id = client.post("/questions", json={"question": "Which cities?"}).json()["question_id"]
    assert reached.wait(10)
    assert client.get(f"/questions/{question_id}/replay").status_code == 409
    release.set()
    assert client.get("/questions/nope/replay").status_code == 404


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_the_replay_route_is_read_only(api, method) -> None:
    client, _, _ = api
    assert getattr(client, method)("/questions/x/replay").status_code == 405
