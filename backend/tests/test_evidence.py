"""Issue #6 (TMP-27): screen 7's evidence, read from the audit log (US-05, RC-13, RC-17, RC-19).

The evidence endpoint returns the recorded verification support, the Data used provenance and
"How I got this" (risk class, risk-grouped checks, executed SQL). Every part must match the
audit record exactly (H10, AR-7), hold no percentage (US-05) and never be a placeholder.
Every test uses the mock provider (AR-11).
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

from app.audit.events import AuditStore
from app.pipeline import evidence as evidence_module
from app.pipeline import risk
from app.pipeline.evidence import CHECK_LABELS, GROUP_TITLES, build_evidence
from tests.test_question_api import CLEAR, EMPTY_PLAN, PLAN, ask, wait

SUM_BY_CATEGORY = {
    "ir_version": 1, "source_table": "orders",
    "columns": [{"table": "orders", "column": "category"}],
    "aggregations": [{"kind": "aggregate", "function": "sum", "column": {"table": "orders", "column": "amount"},
                      "alias": "total amount"}],
    "group_by": [{"table": "orders", "column": "category"}],
    "filters": [{"kind": "compare", "column": {"table": "orders", "column": "status"}, "op": "=",
                 "value": "completed"}],
}


@pytest.fixture
def sample():
    from app.pipeline import loader

    loader.load_sample()


@pytest.fixture
def mock(client):
    from app.api import questions as api
    from app.llm.mock import MockProvider

    provider = MockProvider([], model_name="mock-model")
    client.app.dependency_overrides[api.get_provider_factory] = lambda: (lambda: provider)
    yield provider
    client.app.dependency_overrides.clear()


def run(client, mock, plan: dict) -> tuple[str, dict, dict]:
    mock.add_response(CLEAR)
    mock.add_response(plan)
    question_id = ask(client, "Total amount by category?")
    status = wait(client, question_id)
    body = client.get(f"/questions/{question_id}/evidence")
    assert body.status_code == 200
    return question_id, status, body.json()["evidence"]


def released(question_id: str, event_type: str):
    events = [s.event for s in AuditStore().read(question_id) if s.event.event_type == event_type]
    return events[-1]


def test_the_evidence_matches_the_audit_record(client, sample, mock) -> None:
    question_id, status, evidence = run(client, mock, SUM_BY_CATEGORY)
    assert status["state"] == "done"
    trust, prov = released(question_id, "trust_assessment"), released(question_id, "provenance")
    compiled, risk_event = released(question_id, "compiled_query"), released(question_id, "risk_classification")

    # Verification support: the recorded level and reasons, the note last (RC-17).
    verification = evidence["verification"]
    assert verification["level"] == trust.level and verification["label"] in ("High", "Medium", "Low")
    assert [f"Verification support: {verification['label']}.", *verification["reasons"], verification["note"]] \
        == trust.reasons
    assert verification["note"] == "Verification support is not a probability that the answer is correct."
    assert verification["policy_version"] == trust.policy_version == "trust-policy-v1"

    # Data used: the recorded provenance (RC-19).
    data = evidence["data_used"]
    assert data["sources"] == [s["table"] for s in prov.sources] == ["orders"]
    assert data["columns"] == prov.columns
    assert data["rows_considered"] == prov.rows_considered is not None
    assert (data["returned_rows"], data["truncated"]) == (prov.returned_rows, prov.truncated)
    assert data["fingerprint"] == prov.dataset_fingerprint
    assert data["filters"] == ["orders.status is 'completed'"]

    # How I got this: the SQL exactly as executed, the recorded risk class and checks.
    how = evidence["how"]
    assert how["sql"] == compiled.sql
    assert how["risk_class"] == risk_event.risk_class and how["risk_reasons"] == [r["reason"] for r in risk_event.rules]
    recorded = {c["check"]: c["outcome"] for c in trust.signals["checks"]}
    shown = {c["check"]: c["outcome"] for g in how["check_groups"] for c in g["checks"]}
    assert shown == recorded
    assert how["policies"] == {"risk_policy": risk_event.policy_version, "check_registry": risk_event.registry_version,
                               "trust_policy": trust.policy_version}
    assert evidence["record"]["question_id"] == question_id and evidence["attempt"] == trust.attempt


def test_the_sql_shown_is_the_executed_sql(client, sample, mock) -> None:
    question_id, _, evidence = run(client, mock, SUM_BY_CATEGORY)
    executed = [s.event for s in AuditStore().read(question_id) if s.event.event_type == "execution"]
    assert executed and evidence["how"]["sql"] == released(question_id, "compiled_query").sql
    assert evidence["how"]["sql"].lstrip().upper().startswith("SELECT")


def test_checks_are_grouped_by_the_risk_class_that_adds_them(client, sample, mock) -> None:
    _, _, evidence = run(client, mock, PLAN)  # a join: High risk
    groups = {g["group"]: [c["check"] for c in g["checks"]] for g in evidence["how"]["check_groups"]}
    assert [g["title"] for g in evidence["how"]["check_groups"]] == [t for _, t in GROUP_TITLES][: len(groups)]
    by_class = {e.check: e.classes for e in risk.REGISTRY}
    for check in groups.get("all", []):
        assert by_class[check] == risk.ALL_CLASSES
    for check in groups.get("medium", []):
        assert by_class[check] == risk.MEDIUM_UP
    for check in groups.get("high", []):
        assert by_class[check] == risk.HIGH_ONLY
    assert "join_cardinality" in groups["high"] and "schema_validation" in groups["all"]


def test_a_join_shows_rows_per_source(client, sample, mock) -> None:
    question_id, _, evidence = run(client, mock, PLAN)
    prov = released(question_id, "provenance")
    assert evidence["data_used"]["per_source"] == prov.contributing_rows
    assert {p["table"] for p in evidence["data_used"]["per_source"]} == {"orders", "customers"}


def test_the_answer_records_its_terms(client, sample, mock) -> None:
    _, status, _ = run(client, mock, PLAN)  # counts the 'active customer' term
    terms = status["answer"]["terms"]
    assert [t["name"] for t in terms] == ["active customer"] and terms[0]["description"]


def test_an_empty_result_shows_low_support_with_its_reason(client, sample, mock) -> None:
    _, _, evidence = run(client, mock, EMPTY_PLAN)
    assert evidence["verification"]["level"] == "low"
    assert any("empty_result" in r for r in evidence["verification"]["reasons"])


def test_a_not_available_run_reports_not_available_and_no_answer(client, sample, mock, monkeypatch) -> None:
    from app.pipeline import provenance
    from app.pipeline.executor import QueryDatabaseError

    def broken(sql, **kwargs):
        raise QueryDatabaseError("IOException", "x")

    monkeypatch.setattr(provenance, "run_helper_select", broken)
    _, status, evidence = run(client, mock, SUM_BY_CATEGORY)
    assert status["state"] == "failed" and "answer" not in status
    assert evidence["verification"]["label"] == "Not available"
    assert evidence["verification"]["blocked_by"] == ["provenance"]


def test_a_run_without_recorded_support_has_no_evidence(client, sample, mock) -> None:
    for response in (CLEAR, {"not": "a plan"}, {"not": "a plan"}, {"not": "a plan"}):
        mock.add_response(response)
    question_id = ask(client, "Total amount by category?")
    assert wait(client, question_id)["state"] == "failed"
    assert client.get(f"/questions/{question_id}/evidence").json()["evidence"] is None


def test_the_evidence_waits_for_the_run(client, sample, mock) -> None:
    import threading

    from app.pipeline import question

    gate = threading.Event()
    real = question.run_select

    def slow(sql):
        gate.wait(5)
        return real(sql)

    try:
        question.run_select = slow
        mock.add_response(CLEAR)
        mock.add_response(SUM_BY_CATEGORY)
        question_id = ask(client, "Total amount by category?")
        assert client.get(f"/questions/{question_id}/evidence").status_code == 409
    finally:
        gate.set()
        question.run_select = real
    wait(client, question_id)


def test_no_percentage_or_confidence_appears_in_the_evidence(client, sample, mock) -> None:
    for plan in (SUM_BY_CATEGORY, PLAN, EMPTY_PLAN):
        _, _, evidence = run(client, mock, plan)
        shown = {k: v for k, v in evidence.items() if k != "how"} | {
            "how": {k: v for k, v in evidence["how"].items() if k != "sql"}}
        text = json.dumps(shown).lower()
        # "percentage" appears only as the name of the impossible-percentage data check, never a score.
        assert "%" not in text and "confidence" not in text and "accuracy" not in text
        assert not re.search(r"\d\s*(per ?cent|pct)", text) and "score" not in text
    assert all("%" not in label for label in CHECK_LABELS.values())


def test_a_check_outside_the_registry_is_not_shown_as_required_for_every_query() -> None:
    assert evidence_module._group("not_a_registry_check") == "other"
    assert {key for key, _ in GROUP_TITLES} == {"all", "medium", "high", "other"}


def test_every_registry_check_has_a_plain_name() -> None:
    assert {e.check for e in risk.REGISTRY} <= set(CHECK_LABELS)


def test_the_builder_is_pure_and_calls_no_model() -> None:
    tree = ast.parse(Path(evidence_module.__file__).read_text(encoding="utf-8"))
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not any(m.startswith(("app.llm", "app.pipeline.executor", "duckdb")) for m in modules)
    assert build_evidence([]) is None
    assert not re.search(r"run_select|run_helper_select|generate|complete\(", Path(evidence_module.__file__)
                         .read_text(encoding="utf-8"))
