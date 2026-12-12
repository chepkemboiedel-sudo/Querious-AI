"""Issue #23 (TMP-14): question API with stage progress and audit events.

RC-03, RC-06, RC-09, RC-11, US-03; H3, H5, H10; AR-11, AR-12. Every test uses the mock
provider (AR-11); nothing touches the network.
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import pytest

from app.audit.events import AuditStore
from app.llm.mock import MockProvider
from app.llm.provider import ProviderError
from app.pipeline import loader, question
from app.pipeline.checks import CheckOutcome
from app.pipeline.question import REASONS, STAGES, run_question
from tests.conftest import FIXTURES

PLAN = json.loads((FIXTURES / "planner" / "valid_active_customers_by_city.json").read_text(encoding="utf-8"))
MALFORMED = json.loads((FIXTURES / "planner" / "malformed_plan.json").read_text(encoding="utf-8"))
EMPTY_PLAN = {
    "ir_version": 1, "source_table": "orders",
    "aggregations": [{"kind": "aggregate", "function": "sum",
                      "column": {"table": "orders", "column": "amount"}, "alias": "total sales"}],
    "filters": [{"kind": "compare", "column": {"table": "orders", "column": "status"},
                 "op": "=", "value": "no such status"}],
}
DIGIT = re.compile(r"\d")
CLEAR = {"ambiguous": False, "alternatives": []}  # the ambiguity check's answer for a clear question (#26)


@pytest.fixture
def sample() -> None:
    loader.load_sample()


@pytest.fixture
def use_mock(client):
    """Route the API's provider to a scripted mock (AR-11). Returns the mock."""
    from app.api import questions as api  # the module the client's app was built from

    mock = MockProvider([CLEAR], model_name="mock-model")  # the ambiguity check comes first (#26)
    client.app.dependency_overrides[api.get_provider_factory] = lambda: (lambda: mock)
    yield mock
    client.app.dependency_overrides.clear()


def ask(client, text: str = "Which cities have the most active customers?") -> str:
    response = client.post("/questions", json={"question": text})
    assert response.status_code == 202
    return response.json()["question_id"]


def wait(client, question_id: str, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/questions/{question_id}").json()
        if body["state"] != "working":
            return body
        time.sleep(0.02)
    raise AssertionError("the run did not finish")


def event_types(question_id: str) -> list[str]:
    return [s.event.event_type for s in AuditStore().read(question_id)]


# --- happy path: an executed query backs the table and summary (US-03, RC-03) ------------

def test_clear_question_returns_table_and_summary_from_an_executed_query(client, sample, use_mock,
                                                                        execution_spy) -> None:
    use_mock.add_response(PLAN)
    body = wait(client, ask(client))
    assert body["state"] == "done"
    answer = body["answer"]
    assert answer["status"] == "answered"
    assert answer["rows"] and answer["columns"] == ["city", "active customers"]
    assert answer["headline"] and answer["summary"] and answer["how_i_read"] and answer["plan_steps"]
    purposes = [purpose for purpose, _ in execution_spy.statements]
    # One executed answer SELECT; the rest are the checks' own helper SELECTs (RC-23, #32).
    assert purposes.count("answer") == 1 and set(purposes) <= {"answer", "helper"}


def test_stage_sequence_is_understanding_planning_checking_running(sample) -> None:
    seen: list[str] = []
    outcome = run_question("q-stages", "Which cities?", MockProvider([CLEAR, PLAN]), on_stage=seen.append)
    assert tuple(seen) == STAGES
    assert outcome.answer is not None


def test_no_step_waits_for_confirmation_between_validation_and_execution(sample) -> None:
    # One call runs every stage through to the answer; there is no pause or second call.
    outcome = run_question("q-no-pause", "Which cities?", MockProvider([CLEAR, PLAN]))
    assert outcome.answer is not None
    assert event_types("q-no-pause") == ["question", "clarification", "plan_attempt", "capability", "risk_classification",
                                        "compiled_query", "execution"] + ["check_result"] * 7 + [
        "provenance", "trust_assessment", "answer", "attempt_outcome", "outcome"]  # provenance (#35); 3 base + 3 Medium (#32) + join_cardinality (#33; a grouped term needs no reconciliation)


def test_stage_endpoint_reports_the_current_stage(client, sample, use_mock, monkeypatch) -> None:
    use_mock.add_response(PLAN)
    release = threading.Event()
    reached = threading.Event()
    real = question.run_select

    def held(sql, **kwargs):
        reached.set()
        assert release.wait(10)
        return real(sql, **kwargs)

    monkeypatch.setattr(question, "run_select", held)
    question_id = ask(client)
    assert reached.wait(10)
    working = client.get(f"/questions/{question_id}").json()
    preview = working.pop("preview")  # the checked plan's preview (#36)
    assert working == {"question_id": question_id, "state": "working", "stage": "running",
                       "attempt": 1, "max_attempts": 3}
    assert preview["attempt"] == 1 and preview["risk_class"] in {"low", "medium", "high"}
    release.set()
    assert wait(client, question_id)["state"] == "done"


# --- audit events and stored plans (RC-09, RC-06, H10) ------------------------------------

def test_every_step_writes_audit_events_with_plan_sql_model_and_fingerprint(client, sample, use_mock) -> None:
    use_mock.add_response(PLAN)
    question_id = ask(client)
    wait(client, question_id)
    events = {s.event.event_type: s.event for s in AuditStore().read(question_id)}
    assert list(events) == ["question", "clarification", "plan_attempt", "capability", "risk_classification",
                            "compiled_query", "execution", "check_result", "provenance", "trust_assessment",
                            "answer", "attempt_outcome", "outcome"]
    assert events["question"].dataset_fingerprint == loader.active_dataset().fingerprint
    assert events["plan_attempt"].model == "mock-model"
    assert events["plan_attempt"].prompt_version
    assert events["compiled_query"].sql.upper().startswith("SELECT")
    assert events["execution"].row_count > 0


def test_every_plan_is_stored_so_the_result_can_be_reproduced(sample) -> None:
    from app.pipeline.compiler import compile_plan
    from app.pipeline.ir import parse_plan
    from app.pipeline.validator import validate_plan

    run_question("q-plan", "Which cities?", MockProvider([CLEAR, PLAN]))
    events = {s.event.event_type: s.event for s in AuditStore().read("q-plan")}
    assert parse_plan(events["plan_attempt"].plan) == parse_plan(PLAN)
    # Recompiling the stored plan on the stored date gives the same SQL (RC-06).
    layer = loader.active_semantic_layer()
    validated = validate_plan(events["plan_attempt"].plan, loader.active_dataset().tables, layer)
    import datetime as dt
    again = compile_plan(validated, layer, today=dt.date.fromisoformat(events["compiled_query"].today))
    assert again.sql == events["compiled_query"].sql


def test_failures_are_audited_with_their_stage(sample, execution_spy) -> None:
    # Three malformed plans: each attempt is audited, then the run stops (TMP-19, H6).
    run_question("q-bad", "Which cities?", MockProvider([CLEAR, MALFORMED, MALFORMED, MALFORMED]))
    stored = [s.event for s in AuditStore().read("q-bad")]
    assert [e.event_type for e in stored] == (["question", "clarification"]
                                              + ["plan_attempt", "error", "attempt_outcome"] * 3 + ["outcome"])
    assert stored[2].plan is None and stored[2].model == "mock"
    assert stored[3].stage == "planning"
    assert [e.attempt for e in stored[2:-1]] == [1, 1, 1, 2, 2, 2, 3, 3, 3]
    assert {e.label for e in stored if e.event_type == "attempt_outcome"} == {"not_executed"}
    execution_spy.assert_nothing_ran()


def test_provider_failure_is_audited_and_runs_nothing(sample, execution_spy) -> None:
    outcome = run_question("q-down", "Which cities?",
                           MockProvider([CLEAR, ProviderError("unavailable", "service down")]))
    assert outcome.failure.reason == "service_unavailable"
    assert event_types("q-down") == ["question", "clarification", "plan_attempt", "error", "attempt_outcome", "outcome"]
    execution_spy.assert_nothing_ran()


def test_missing_key_is_audited_and_never_shown(client, sample, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("QUERIOUS_LLM_MODEL", "some-model")
    body = wait(client, ask(client))  # the real factory: Gemini from the environment
    assert body["state"] == "failed" and body["failure"]["reason"] == "service_not_configured"
    # The ambiguity check is the first model call, so the missing key shows there (#26).
    assert AuditStore().read(body["question_id"])[-1].event.stage == "understanding"  # the outcome (#37)


def test_database_error_is_audited_under_running(sample, monkeypatch) -> None:
    from app.pipeline.executor import QueryDatabaseError

    def broken(sql, **kwargs):
        raise QueryDatabaseError("BinderException", "column 42 not found")

    monkeypatch.setattr(question, "run_select", broken)
    outcome = run_question("q-db", "Which cities?", MockProvider([CLEAR, PLAN, PLAN, PLAN]))
    assert outcome.failure.stage == "running" and outcome.failure.reason == "query"
    assert outcome.failure.attempts == 3
    assert event_types("q-db")[-3:] == ["error", "attempt_outcome", "outcome"]
    labels = [s.event.label for s in AuditStore().read("q-db") if s.event.event_type == "attempt_outcome"]
    assert labels == ["executed_failed_checks"] * 3  # each query reached the database


# --- result checks report under the running stage ----------------------------------------

def test_result_checks_run_and_report_under_the_running_stage(sample, monkeypatch) -> None:
    stages: list[str] = []

    def checks(validated, compiled, result):
        return [CheckOutcome("row_count_seen", "passed", f"stage={stages[-1]}", "test-v1")]

    monkeypatch.setattr(question, "RESULT_CHECKS", checks)
    monkeypatch.setattr(question, "MEDIUM_RESULT_CHECKS", lambda *args: [])
    run_question("q-check", "Which cities?", MockProvider([CLEAR, PLAN]), on_stage=stages.append)
    recorded = [s.event for s in AuditStore().read("q-check")
                if s.event.event_type == "check_result" and s.event.check == "row_count_seen"]
    assert [(c.check, c.passed, c.outcome, c.detail, c.config_version) for c in recorded] == [
        ("row_count_seen", True, "passed", "stage=running", "test-v1")]


def test_a_failed_result_check_returns_no_number(sample, monkeypatch) -> None:
    monkeypatch.setattr(question, "RESULT_CHECKS",
                        lambda v, c, r: [CheckOutcome("always_fails", "failed", None, "test-v1")])
    outcome = run_question("q-fail-check", "Which cities?", MockProvider([CLEAR, PLAN, PLAN, PLAN]))
    assert outcome.answer is None and outcome.failure.reason == "checks"
    assert outcome.failure.stage == "running"


# --- H5: no number without an executed result --------------------------------------------

def test_required_h5_failed_run_response_has_no_number(client, sample, use_mock) -> None:
    for _ in range(3):  # every attempt fails (TMP-19)
        use_mock.add_response(MALFORMED)
    body = wait(client, ask(client))
    assert body["state"] == "failed" and "answer" not in body
    assert body["failure"]["message"] == REASONS["plan_invalid"]
    assert not DIGIT.search(json.dumps(body["failure"]))


def test_required_h5_empty_result_response_has_no_number(client, sample, use_mock) -> None:
    use_mock.add_response(EMPTY_PLAN)
    body = wait(client, ask(client))
    answer = body["answer"]
    assert answer["status"] == "empty" and answer["rows"] == [] and answer["row_count"] == 0
    assert answer["headline"] is None and answer["summary"] is None
    assert not DIGIT.search(answer["message"])


def test_every_failure_reason_holds_no_number() -> None:
    assert not any(DIGIT.search(text) for text in REASONS.values())


def test_no_dataset_fails_without_running(client, use_mock, execution_spy) -> None:
    body = wait(client, ask(client))
    assert body["failure"]["reason"] == "no_dataset"
    execution_spy.assert_nothing_ran()
    assert use_mock.calls == []


# --- the browser never receives SQL before it runs (RC-13) --------------------------------

def test_no_sql_reaches_the_browser_before_or_after_execution(client, sample, use_mock, monkeypatch) -> None:
    use_mock.add_response(PLAN)
    seen: list[str] = []
    real = question.run_select

    def spy(sql, **kwargs):
        # The moment before execution: everything the browser can ask for right now.
        seen.append(client.get(f"/questions/{current['id']}").text)
        seen.append(client.get(f"/questions/{current['id']}/events").text)
        return real(sql, **kwargs)

    current: dict[str, str] = {}
    monkeypatch.setattr(question, "run_select", spy)
    current["id"] = ask(client)
    final = wait(client, current["id"])
    sql = next(s.event.sql for s in AuditStore().read(current["id"]) if s.event.event_type == "compiled_query")
    for text in seen + [json.dumps(final)]:
        assert sql not in text
        assert '"sql"' not in text


# --- the events endpoint: after the run, read-only, no row values ------------------------

def test_events_endpoint_returns_the_audit_trail_after_the_run(client, sample, use_mock) -> None:
    use_mock.add_response(PLAN)
    question_id = ask(client)
    wait(client, question_id)
    body = client.get(f"/questions/{question_id}/events").json()
    assert [e["event_type"] for e in body["events"]] == ["question", "clarification", "plan_attempt", "capability",
                                                         "risk_classification", "compiled_query", "execution"] + ["check_result"] * 7 + [
        "provenance", "trust_assessment", "answer", "attempt_outcome", "outcome"]
    assert [e["sequence"] for e in body["events"]] == sorted(e["sequence"] for e in body["events"])


def test_only_the_answer_event_holds_row_values(client, sample, use_mock) -> None:
    # The answer event is the RC-09 result summary (#37, ADR 0007): the only place result values are kept.
    use_mock.add_response(PLAN)
    question_id = ask(client)
    rows = wait(client, question_id)["answer"]["rows"]
    events = client.get(f"/questions/{question_id}/events").json()["events"]
    cities = {row[0] for row in rows}
    others = json.dumps([e for e in events if e["event_type"] != "answer"])
    assert cities and not any(f'"{city}"' in others for city in cities)
    [answer] = [e for e in events if e["event_type"] == "answer"]
    assert [row[0] for row in answer["rows"]] == [row[0] for row in rows]


def test_events_endpoint_waits_for_the_run_to_finish(client, sample, use_mock, monkeypatch) -> None:
    use_mock.add_response(PLAN)
    release, reached = threading.Event(), threading.Event()
    real = question.run_select

    def held(sql, **kwargs):
        reached.set()
        assert release.wait(10)
        return real(sql, **kwargs)

    monkeypatch.setattr(question, "run_select", held)
    question_id = ask(client)
    assert reached.wait(10)
    assert client.get(f"/questions/{question_id}/events").status_code == 409
    release.set()
    wait(client, question_id)
    assert client.get(f"/questions/{question_id}/events").status_code == 200


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_events_endpoint_cannot_change_anything(client, sample, use_mock, method) -> None:
    use_mock.add_response(PLAN)
    question_id = ask(client)
    wait(client, question_id)
    before = AuditStore().read_all()
    assert getattr(client, method)(f"/questions/{question_id}/events").status_code == 405
    assert AuditStore().read_all() == before


def test_events_route_is_get_only_and_unknown_ids_are_404(client) -> None:
    assert set(client.app.openapi()["paths"]["/questions/{question_id}/events"]) == {"get"}
    assert client.get("/questions/nope/events").status_code == 404
    assert client.get("/questions/nope").status_code == 404


# --- understanding: the ambiguity check (#26), then a marked pass-through for TMP-20 ------

def test_understanding_stage_is_marked_as_a_pass_through() -> None:
    source = Path(question.__file__).read_text(encoding="utf-8")
    assert "PASS-THROUGH until TMP-20" in source


# --- module boundaries (ARCHITECTURE Section 4) -------------------------------------------

def _imports(path: Path) -> set[str]:
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    return names | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}


def test_the_api_imports_nothing_from_llm() -> None:
    app_dir = Path(question.__file__).resolve().parents[1]
    for path in sorted((app_dir / "api").glob("*.py")) + [app_dir / "main.py"]:
        assert not {m for m in _imports(path) if m.startswith("app.llm")}, path.name


def test_only_the_planner_imports_llm_in_the_pipeline_so_far() -> None:
    pipeline = Path(question.__file__).resolve().parent
    users = {p.name for p in pipeline.glob("*.py") if any(m.startswith("app.llm") for m in _imports(p))}
    assert users <= {"planner.py", "ambiguity.py"}


# --- "Attempt n of 3" (TMP-19, Issue #10) -------------------------------------------------

def test_status_reports_the_current_attempt_for_attempt_n_of_3(client, sample, use_mock, monkeypatch) -> None:
    use_mock.add_response(MALFORMED)
    use_mock.add_response(PLAN)
    release, reached = threading.Event(), threading.Event()
    real = question.run_select

    def held(sql, **kwargs):
        reached.set()
        assert release.wait(10)
        return real(sql, **kwargs)

    monkeypatch.setattr(question, "run_select", held)
    question_id = ask(client)
    assert reached.wait(10)
    working = client.get(f"/questions/{question_id}").json()
    assert (working["stage"], working["attempt"], working["max_attempts"]) == ("running", 2, 3)
    release.set()
    assert wait(client, question_id)["state"] == "done"


def test_after_the_third_failure_the_question_fails_with_no_number(client, sample, use_mock) -> None:
    for _ in range(3):
        use_mock.add_response(MALFORMED)
    use_mock.add_response(PLAN)  # never asked for: no fourth attempt
    body = wait(client, ask(client))
    assert body["state"] == "failed" and "answer" not in body
    assert (body["attempt"], body["max_attempts"]) == (3, 3)
    assert not DIGIT.search(json.dumps(body["failure"]))
    assert len(use_mock.calls) == 4  # the ambiguity check and three plans
