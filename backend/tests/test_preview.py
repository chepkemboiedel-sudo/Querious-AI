"""Issue #36 (TMP-26): the capability and risk preview, before the answer query runs.

US-07, US-11, RC-18, RC-20; H1, H3, H9; POLICY P-4, E-1. Every test uses the scripted mock
provider (AR-11).
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import pytest

from app.llm.mock import MockProvider
from app.pipeline import loader, question
from app.pipeline.ir import parse_plan
from app.pipeline.preview import build_preview
from app.pipeline.question import continue_question, run_question
from app.pipeline.risk import classify
from app.pipeline.validator import validate_plan

FIXTURES = Path(__file__).parent / "fixtures"
PLAN = json.loads((FIXTURES / "planner" / "valid_active_customers_by_city.json").read_text(encoding="utf-8"))
CLEAR = {"ambiguous": False, "alternatives": []}
UNKNOWN_COLUMN = {**PLAN, "columns": [{"table": "customers", "column": "region"}],
                  "group_by": [{"table": "customers", "column": "region"}]}
COUNT = {"ir_version": 1, "source_table": "orders",
         "aggregations": [{"kind": "aggregate", "function": "count", "alias": "orders"}]}
BY_CATEGORY = {"ir_version": 1, "source_table": "orders",
               "aggregations": [{"kind": "aggregate", "function": "sum",
                                 "column": {"table": "orders", "column": "amount"}, "alias": "total"}],
               "group_by": [{"table": "orders", "column": "category"}]}
SUM_BY_CITY = {"ir_version": 1, "source_table": "orders", "joins": ["orders_to_customers"],
               "aggregations": [{"kind": "aggregate", "function": "sum",
                                 "column": {"table": "orders", "column": "amount"}, "alias": "total"}],
               "group_by": [{"table": "customers", "column": "city"}]}
# Wording that would promise accuracy or speed (RC-20, POLICY E-1), or show SQL (RC-13).
PROMISES = re.compile(r"\b(correct|accurate|accuracy|guarantee\w*|certain|fast|quick\w*|seconds?|instant\w*)\b"
                      r"|\b(select|from|where|join on)\b\s", re.IGNORECASE)


@pytest.fixture
def sample() -> None:
    loader.load_sample()


def preview_for(plan: dict, *, clarified: bool = False):
    summary, layer = loader.active_dataset(), loader.active_semantic_layer()
    validated = validate_plan(parse_plan(plan), summary.tables, layer)
    return build_preview(validated, classify(validated, clarified=clarified, tables=summary.tables), 1)


# --- one preview per risk class ----------------------------------------------------------------

def test_a_low_risk_plan(sample) -> None:
    p = preview_for(COUNT)
    assert (p.risk_class, p.risk_label, p.operations, p.extra_checks) == ("low", "Low", ("count",), ())
    assert p.reason == "The plan counts rows of one table."


def test_a_medium_risk_plan_lists_its_extra_checks(sample) -> None:
    p = preview_for(BY_CATEGORY)
    assert (p.risk_class, p.risk_label) == ("medium", "Medium")
    assert p.operations == ("total", "grouping by category")
    assert "The plan groups rows." in p.reason and "aggregates values" in p.reason
    assert "Each calculation fits its column's type" in p.extra_checks
    assert "The grouping matches the question" in p.extra_checks


def test_a_high_risk_plan_names_the_join(sample) -> None:
    p = preview_for(SUM_BY_CITY)
    assert (p.risk_class, p.risk_label) == ("high", "High")
    assert p.operations[-1] == "declared join" and "declared join" in p.reason
    assert "The join matches its declared relationship" in p.extra_checks
    # Only the checks this class adds; the every-query checks are not repeated.
    assert "The query is a single read-only SELECT" not in p.extra_checks


@pytest.mark.parametrize("plan", [COUNT, BY_CATEGORY, SUM_BY_CITY, PLAN])
def test_the_preview_promises_nothing_and_shows_no_sql(sample, plan) -> None:
    text = json.dumps(preview_for(plan).for_api())
    assert not PROMISES.search(text), text
    assert not re.search(r"\d+\.\d+|%", text)  # no values or percentages from the data


# --- order: preview before execution, then no waiting ------------------------------------------

def test_the_preview_comes_before_the_execution(sample, monkeypatch) -> None:
    log: list[str] = []
    real = question.run_select

    def spy(sql, **kwargs):
        if kwargs.get("purpose", "answer") == "answer":
            log.append("execution")
        return real(sql, **kwargs)

    monkeypatch.setattr(question, "run_select", spy)
    outcome = run_question("q-order", "Which cities?", MockProvider([CLEAR, PLAN]),
                           on_preview=lambda p: log.append("preview"))
    assert outcome.answer is not None
    assert log == ["preview", "execution"]


def test_the_query_runs_without_waiting_for_the_user(sample) -> None:
    seen = []
    outcome = run_question("q-nowait", "Which cities?", MockProvider([CLEAR, PLAN]), on_preview=seen.append)
    # One call goes from the preview straight to the answer: there is no confirmation step.
    assert len(seen) == 1 and outcome.answer is not None


def test_a_corrected_plan_updates_the_preview(sample, monkeypatch) -> None:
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
    seen = []
    run_question("q-cor", "Total by category", MockProvider([CLEAR, COUNT, BY_CATEGORY]), on_preview=seen.append)
    assert [(p.attempt, p.risk_class) for p in seen] == [(1, "low"), (2, "medium")]


def test_a_refused_plan_gets_no_preview(sample) -> None:
    seen = []
    run_question("q-ref", "Which regions?", MockProvider([CLEAR] + [UNKNOWN_COLUMN] * 3), on_preview=seen.append)
    assert seen == []  # only a plan that passed validation is previewed


def test_a_clarified_question_is_previewed_as_high(sample) -> None:
    from tests.test_ambiguity import AMBIGUOUS, PLAN_BY_CITY, QUESTION

    seen = []
    mock = MockProvider([AMBIGUOUS, PLAN_BY_CITY])
    first = run_question("q-cl", QUESTION, mock)
    continue_question("q-cl", QUESTION, first.clarification, 1, mock, on_preview=seen.append)
    assert seen and seen[0].risk_class == "high" and "clarification" in seen[0].reason


# --- the stage API --------------------------------------------------------------------------

@pytest.fixture
def api_mock(client):
    from app.api import questions as api

    mock = MockProvider([CLEAR])
    client.app.dependency_overrides[api.get_provider_factory] = lambda: (lambda: mock)
    yield mock
    client.app.dependency_overrides.clear()


def test_the_stage_api_returns_the_preview_before_the_query_runs(client, sample, api_mock, monkeypatch) -> None:
    api_mock.add_response(BY_CATEGORY)
    release, reached = threading.Event(), threading.Event()
    real = question.run_select

    def held(sql, **kwargs):
        if kwargs.get("purpose", "answer") == "answer":
            reached.set()
            assert release.wait(10)
        return real(sql, **kwargs)

    monkeypatch.setattr(question, "run_select", held)
    question_id = client.post("/questions", json={"question": "Total by category"}).json()["question_id"]
    assert reached.wait(10)
    body = client.get(f"/questions/{question_id}").json()
    release.set()
    assert body["state"] == "working" and body["stage"] == "running"
    preview = body["preview"]
    assert set(preview) == {"attempt", "operations", "risk_class", "risk_label", "reason", "extra_checks"}
    assert preview["risk_label"] == "Medium" and preview["operations"] == ["total", "grouping by category"]
    assert "sql" not in json.dumps(body).lower()
    deadline = time.monotonic() + 20
    while client.get(f"/questions/{question_id}").json()["state"] == "working":
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_the_stage_api_has_no_preview_before_the_plan_is_checked(client, sample, api_mock, monkeypatch) -> None:
    api_mock.add_response(BY_CATEGORY)
    release, reached = threading.Event(), threading.Event()
    real = question.validate_plan

    def held(*args, **kwargs):
        reached.set()
        assert release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(question, "validate_plan", held)
    question_id = client.post("/questions", json={"question": "Total by category"}).json()["question_id"]
    assert reached.wait(10)
    body = client.get(f"/questions/{question_id}").json()
    release.set()
    assert body["state"] == "working" and body["preview"] is None
