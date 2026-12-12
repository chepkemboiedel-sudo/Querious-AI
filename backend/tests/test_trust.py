"""Issue #34 (TMP-24): the deterministic trust policy (RC-17, US-05, DD-08; H6, H11).

Table-driven tests over fixed signal fixtures for every RC-17 branch, then the pipeline: the
level, reasons, signals and policy version are stored, and Not available blocks the answer.
Every pipeline test uses the mock provider (AR-11).
"""

from __future__ import annotations

import ast
import datetime as dt
import re
from dataclasses import replace
from pathlib import Path

import pytest

from app.audit.events import AuditStore, TrustAssessmentEvent
from app.llm.mock import MockProvider
from app.pipeline import loader, question, trust
from app.pipeline.executor import QueryResult
from app.pipeline.question import continue_question, run_question
from app.pipeline.trust import NOT_A_PROBABILITY, TRUST_POLICY_VERSION, CheckSignal, TrustSignals, assess

TODAY = dt.date(2026, 12, 10)
CLEAR = {"ambiguous": False, "alternatives": []}

PASSED = (CheckSignal("schema_validation", "passed", True), CheckSignal("read_only_safety", "passed", True),
          CheckSignal("execution_limits", "passed", True), CheckSignal("empty_result", "passed", True),
          CheckSignal("aggregate_type", "passed", True))
CLEAN = TrustSignals(interpretation="clear", validated=True, compiled=True, executed=True, attempt=1,
                     checks=PASSED, truncated=False, provenance_complete=True)


def with_check(signals: TrustSignals, check: CheckSignal) -> TrustSignals:
    return replace(signals, checks=(*[c for c in signals.checks if c.check != check.check], check))


WARNING = CheckSignal("null_handling", "warning", True, "Some values of 'amount' are blank and were left out.")
EMPTY = CheckSignal("empty_result", "warning", True, "The query returned no rows.")

# Every RC-17 branch: (name, signals, level, blocked_by).
BRANCHES = [
    ("clear meaning, all passed", CLEAN, "high", ()),
    ("chosen meaning, all passed", replace(CLEAN, interpretation="chosen"), "high", ()),
    ("one corrected attempt", replace(CLEAN, attempt=2), "medium", ()),
    ("two corrected attempts", replace(CLEAN, attempt=3), "medium", ()),
    ("a check warning", with_check(CLEAN, WARNING), "low", ()),
    ("an empty result", with_check(CLEAN, EMPTY), "low", ()),
    ("a truncated result", replace(CLEAN, truncated=True), "low", ()),
    ("a warning from a check that is not mandatory", with_check(CLEAN, replace(WARNING, mandatory=False)), "low", ()),
    ("low overrides medium (warning)", with_check(replace(CLEAN, attempt=2), WARNING), "low", ()),
    ("low overrides medium (truncation)", replace(CLEAN, attempt=3, truncated=True), "low", ()),
    ("a failed mandatory check", with_check(CLEAN, CheckSignal("join_cardinality", "failed", True)),
     "not_available", ("failed_checks",)),
    ("an unavailable mandatory check", with_check(CLEAN, CheckSignal("reconciliation", "unavailable", True)),
     "not_available", ("unavailable_checks",)),
    ("a mandatory check that did not run", with_check(CLEAN, CheckSignal("date_boundary", "not_run", True)),
     "not_available", ("unavailable_checks",)),
    ("unresolved ambiguity", replace(CLEAN, interpretation="unresolved"), "not_available", ("interpretation",)),
    ("incomplete provenance", replace(CLEAN, provenance_complete=False, provenance_missing=("rows considered",)),
     "not_available", ("provenance",)),
    ("a stage that did not finish", replace(CLEAN, executed=False), "not_available", ("stages",)),
    ("not available overrides low and medium",
     replace(with_check(replace(CLEAN, attempt=2, truncated=True), CheckSignal("reconciliation", "unavailable", True)),
             provenance_complete=False), "not_available", ("unavailable_checks", "provenance")),
]


@pytest.mark.parametrize(("name", "signals", "level", "blocked"), BRANCHES, ids=[b[0] for b in BRANCHES])
def test_every_rc17_branch_gives_exactly_its_level(name, signals, level, blocked) -> None:
    result = assess(signals)
    assert (result.level, result.blocked_by) == (level, blocked)
    assert result.released == (level != "not_available")
    assert result.policy_version == TRUST_POLICY_VERSION == "trust-policy-v1"


def test_the_policy_is_a_pure_function() -> None:
    for _, signals, _, _ in BRANCHES:
        assert assess(signals) == assess(signals)


def test_a_check_that_is_not_mandatory_and_fails_does_not_block() -> None:
    assert assess(with_check(CLEAN, CheckSignal("impossible_percentage", "failed", False))).level == "high"


# --- reasons (templates; RISK-04, screen 7) -----------------------------------------------------

@pytest.mark.parametrize(("name", "signals", "level", "blocked"), BRANCHES, ids=[b[0] for b in BRANCHES])
def test_each_level_has_plain_language_reasons_and_the_note(name, signals, level, blocked) -> None:
    reasons = assess(signals).reasons
    label = {"high": "High", "medium": "Medium", "low": "Low", "not_available": "Not available"}[level]
    assert reasons[0].startswith(f"Verification support: {label}")
    assert reasons[-1] == NOT_A_PROBABILITY == "Verification support is not a probability that the answer is correct."
    assert len(reasons) >= 3 and all(r.endswith(".") for r in reasons)


def test_reasons_name_what_lowered_or_blocked_the_level() -> None:
    low = assess(with_check(replace(CLEAN, truncated=True), WARNING)).reasons
    assert "A check left a warning (null_handling): Some values of 'amount' are blank and were left out." in low
    assert "The table shows only part of the result, because it reached the row limit." in low
    assert "The plan was corrected before this answer." in assess(replace(CLEAN, attempt=2)).reasons
    blocked = assess(with_check(CLEAN, CheckSignal("reconciliation", "unavailable", True))).reasons
    assert "A required check could not run: reconciliation." in blocked
    assert "You chose the meaning of your question." in assess(replace(CLEAN, interpretation="chosen")).reasons


def test_no_percentage_score_or_forbidden_term_is_produced_anywhere() -> None:
    texts = [r for _, signals, _, _ in BRANCHES for r in assess(signals).reasons]
    source = Path(trust.__file__).read_text(encoding="utf-8")
    for text in texts:
        assert "%" not in text and not re.search(r"\d", text)
        lowered = text.lower()
        assert "confidence" not in lowered and "accuracy" not in lowered and "guaranteed" not in lowered
        # "correct" appears only in the required note that it is not a probability of it (RISK-04).
        assert not re.search(r"\bcorrect\b", lowered) or text == NOT_A_PROBABILITY
    # No numeric score in the result, and no percentage or confidence anywhere in the module's code.
    assert {f for f in trust.TrustAssessment.__dataclass_fields__} == {"level", "reasons", "blocked_by",
                                                                       "policy_version"}
    tree = ast.parse(source)
    docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and node.body
                  and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
    strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
               and id(n) not in docstrings]
    names = [n.id for n in ast.walk(tree) if isinstance(n, ast.Name)] + [
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)]
    for text in strings + names:
        assert "%" not in text and "confidence" not in text.lower() and "percent" not in text.lower(), text


def test_the_policy_calls_no_model() -> None:
    tree = ast.parse(Path(trust.__file__).read_text(encoding="utf-8"))
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not any(m.startswith(("app.llm", "app.pipeline")) for m in modules)  # pure: no pipeline imports
    assert question.TRUST_POLICY is assess


# --- in the pipeline: stored with its signals; Not available blocks (H5, H10, H11) -------------------

@pytest.fixture
def sample() -> None:
    loader.load_sample()


AMOUNT = {"table": "orders", "column": "amount"}
CATEGORY = {"table": "orders", "column": "category"}


def agg(function: str, column: dict | None = AMOUNT, alias: str = "total") -> dict:
    measure = {"kind": "aggregate", "function": function, "alias": alias}
    if column is not None:
        measure["column"] = column
    return measure


def plan(**parts) -> dict:
    return {"ir_version": 1, "source_table": "orders", **parts}


def trust_events(question_id: str) -> list[TrustAssessmentEvent]:
    return [s.event for s in AuditStore().read(question_id) if s.event.event_type == "trust_assessment"]


def test_the_level_policy_version_and_signals_are_stored(sample) -> None:
    outcome = run_question("q-trust", "Total by category?", MockProvider([CLEAR, plan(
        columns=[CATEGORY], aggregations=[agg("sum")], group_by=[CATEGORY])]), today=TODAY)
    assert outcome.answer is not None
    [event] = trust_events("q-trust")
    assert event.policy_version == "trust-policy-v1" and event.level == "high"
    assert event.reasons[-1] == NOT_A_PROBABILITY
    signals = event.signals
    assert (signals["interpretation"], signals["attempt"], signals["provenance_complete"]) == ("clear", 1, True)
    recorded = {c["check"]: c for c in signals["checks"]}
    assert {"schema_validation", "read_only_safety", "execution_limits", "empty_result", "aggregate_type"} <= set(recorded)
    # The signals match the check_result events of the same attempt (H10).
    for s in AuditStore().read("q-trust"):
        if s.event.event_type == "check_result":
            assert recorded[s.event.check]["outcome"] == s.event.outcome


def test_a_corrected_answer_has_medium_support(sample) -> None:
    bad = plan(aggregations=[agg("sum", {"table": "orders", "column": "order_id"})])
    good = plan(aggregations=[agg("sum")])
    outcome = run_question("q-medium", "Total?", MockProvider([CLEAR, bad, good]), today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 2
    [event] = trust_events("q-medium")
    assert (event.attempt, event.level) == (2, "medium")


def test_an_empty_result_has_low_support(sample) -> None:
    empty = plan(aggregations=[agg("sum")],
                 filters=[{"kind": "compare", "column": {"table": "orders", "column": "status"},
                           "op": "=", "value": "no such status"}])
    run_question("q-low", "Total?", MockProvider([CLEAR, empty]), today=TODAY)
    [event] = trust_events("q-low")
    assert event.level == "low" and any("empty_result" in r for r in event.reasons)


def test_a_truncated_result_has_low_support(sample, monkeypatch) -> None:
    real = question.run_select

    def truncated(sql):
        result = real(sql)
        return QueryResult(columns=result.columns, rows=result.rows, row_count=result.row_count, truncated=True,
                           elapsed_ms=result.elapsed_ms, purpose=result.purpose)

    monkeypatch.setattr(question, "run_select", truncated)
    run_question("q-trunc", "Orders?", MockProvider([CLEAR, plan(aggregations=[agg("count", None)])]), today=TODAY)
    [event] = trust_events("q-trunc")
    assert event.level == "low" and event.signals["truncated"] is True


def test_a_chosen_meaning_is_recorded_as_chosen(sample) -> None:
    from tests.test_ambiguity import AMBIGUOUS, PLAN_BY_CITY, QUESTION

    mock = MockProvider([AMBIGUOUS, PLAN_BY_CITY])
    first = run_question("q-chosen", QUESTION, mock, today=TODAY)
    continue_question("q-chosen", QUESTION, first.clarification, 1, mock, today=TODAY)
    [event] = trust_events("q-chosen")
    assert event.signals["interpretation"] == "chosen" and event.level != "not_available"


def test_an_unavailable_mandatory_check_is_not_available_and_blocks(sample, monkeypatch) -> None:
    from app.pipeline.checks import medium
    from app.pipeline.executor import QueryDatabaseError

    def broken(sql, **kwargs):
        raise QueryDatabaseError("IOException", "x")

    monkeypatch.setattr(medium, "run_helper_select", broken)
    outcome = run_question("q-na", "Total?", MockProvider([CLEAR, plan(aggregations=[agg("sum")])]), today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "checks_unavailable"
    assert not re.search(r"\d", outcome.failure.message)
    [event] = trust_events("q-na")
    assert event.level == "not_available" and event.blocked_by == ["unavailable_checks"]


def test_incomplete_provenance_is_not_available_and_blocks(sample, monkeypatch) -> None:
    from app.pipeline import provenance
    from app.pipeline.executor import QueryDatabaseError

    def broken(sql, **kwargs):
        raise QueryDatabaseError("IOException", "x")

    monkeypatch.setattr(provenance, "run_helper_select", broken)
    outcome = run_question("q-na-p", "Orders?", MockProvider([CLEAR, plan(aggregations=[agg("count", None)])]),
                           today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "provenance_incomplete"
    [event] = trust_events("q-na-p")
    assert event.level == "not_available" and event.blocked_by == ["provenance"]
    assert any("rows considered" in r for r in event.reasons)


def test_a_mandatory_check_that_is_not_built_is_logged_but_does_not_block(sample, monkeypatch) -> None:
    # Owner decision on #31 and 5A on #32: an unbuilt check is recorded as not run, not blocking.
    from dataclasses import replace as swap

    from app.pipeline import risk

    registry = tuple(swap(e, implemented=False, planned_in="later") if e.check == "aggregate_type" else e
                     for e in risk.REGISTRY)
    monkeypatch.setattr(risk, "REGISTRY", registry)
    outcome = run_question("q-unbuilt", "Total?", MockProvider([CLEAR, plan(aggregations=[agg("sum")])]), today=TODAY)
    assert outcome.answer is not None
    [event] = trust_events("q-unbuilt")
    recorded = {c["check"]: c for c in event.signals["checks"]}
    assert (recorded["aggregate_type"]["outcome"], recorded["aggregate_type"]["mandatory"]) == ("not_run", False)
    assert event.level != "not_available"


def test_a_built_mandatory_check_with_no_outcome_is_named_when_it_blocks(sample, monkeypatch) -> None:
    from app.pipeline.checks import medium

    monkeypatch.setitem(medium.MEDIUM_CHECKS, "aggregate_type", lambda ctx: None)  # gives no outcome

    real = question.MEDIUM_RESULT_CHECKS

    def drop_aggregate_type(*args, **kwargs):
        return [o for o in real(*args, **kwargs) if o is not None and o.check != "aggregate_type"]

    monkeypatch.setattr(question, "MEDIUM_RESULT_CHECKS", drop_aggregate_type)
    outcome = run_question("q-none", "Total?", MockProvider([CLEAR, plan(aggregations=[agg("sum")])]), today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "checks_unavailable"
    errors = [s.event for s in AuditStore().read("q-none") if s.event.event_type == "error"]
    assert "aggregate_type" in errors[-1].message


def test_the_trust_event_round_trips(tmp_path) -> None:
    from app.audit.events import EVENT_SCHEMA_VERSION

    store = AuditStore(tmp_path / "audit.sqlite")
    event = TrustAssessmentEvent(question_id="q", attempt=1, level="high", reasons=["Verification support: High."],
                                 signals={"attempt": 1}, policy_version="trust-policy-v1")
    store.append(event)
    [back] = [s.event for s in store.read("q")]
    assert back == event and back.schema_version == EVENT_SCHEMA_VERSION == 7
    with pytest.raises(ValueError):
        TrustAssessmentEvent(question_id="q", level="92%", policy_version="v")
