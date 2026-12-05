"""Issue #19 (TMP-09): the LLM query planner (US-03, US-12, RC-02, RC-06, RC-07; H1, H2, H4, H13).

Every test uses the mock provider (AR-11). No network, no real model.
"""

from __future__ import annotations

import ast
import csv
import io
import json
from pathlib import Path

import duckdb
import pytest

from app.llm.mock import MockProvider
from app.llm.provider import ProviderError
from app.pipeline import executor, loader, planner
from app.pipeline.ir import QueryPlan, parse_plan, plan_json_schema
from app.pipeline.planner import (
    PROMPT_VERSION,
    PlannerOutputError,
    PlannerResult,
    build_prompt,
    plan_query,
    strip_literals,
)
from app.pipeline.validator import PlanValidationError, validate_plan
from tests.conftest import FIXTURES

RESPONSES = FIXTURES / "planner"
SAMPLE_DATA = Path(loader.__file__).parent / "sample_data"


def response(name: str) -> dict:
    return json.loads((RESPONSES / name).read_text(encoding="utf-8"))


@pytest.fixture
def sample():
    """The built-in sample, really loaded: its stored profile and semantic-layer section."""
    loader.load_sample()
    return loader.active_dataset().tables, loader.active_semantic_layer()


@pytest.fixture
def no_execution(monkeypatch):
    """Records any attempt to open a database. The planner must make none."""
    calls: list[object] = []
    monkeypatch.setattr(duckdb, "connect", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(executor, "connect_read_only", lambda *a, **k: calls.append(a))
    return calls


def _sent(mock: MockProvider) -> str:
    """Everything that would have gone to the model: the prompt and the schema."""
    assert len(mock.calls) == 1
    return mock.calls[0].prompt + "\n" + json.dumps(mock.calls[0].schema, ensure_ascii=False)


# --- the call goes through the provider interface, with the IR's JSON Schema ------------

def test_valid_response_becomes_a_plan_with_model_and_prompt_version(sample, no_execution) -> None:
    tables, layer = sample
    mock = MockProvider([response("valid_active_customers_by_city.json")], model_name="mock-model-1")
    result = plan_query("Which 5 cities have the most active customers?", tables, layer, mock)
    assert isinstance(result, PlannerResult)
    assert isinstance(result.plan, QueryPlan)
    assert result.plan == parse_plan(response("valid_active_customers_by_city.json"))
    assert (result.model, result.prompt_version) == ("mock-model-1", PROMPT_VERSION)
    assert mock.calls[0].schema == plan_json_schema()
    assert no_execution == []
    # The draft is what the validator expects next (TMP-10).
    assert validate_plan(result.plan, tables, layer).terms["active customer"].join == "orders_to_customers"


def test_planner_imports_no_model_sdk_and_no_executor() -> None:
    tree = ast.parse(Path(planner.__file__).read_text(encoding="utf-8"))
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imported |= {a.name for node in ast.walk(tree) if isinstance(node, ast.Import) for a in node.names}
    assert "app.llm.provider" in imported
    assert not {m for m in imported if m and (m.startswith(("google", "openai", "anthropic", "duckdb",
                                                             "sqlite3", "app.pipeline.executor",
                                                             "app.llm.gemini", "app.pipeline.loader")))}


# --- the prompt holds only what H4 allows ----------------------------------------------

def test_prompt_holds_the_schema_definitions_and_question_only(sample) -> None:
    tables, layer = sample
    prompt = build_prompt("How many active customers are there?", tables, layer)
    head, _, body = prompt.partition("\n\n")
    assert head == planner.INSTRUCTIONS
    context = json.loads(body)
    assert set(context) == {"schema", "semantic_layer", "question"}
    assert context["question"] == "How many active customers are there?"
    assert context["schema"] == {"tables": [
        {"name": t.name, "columns": [{"name": c.name, "type": c.type} for c in t.columns]}
        for t in tables]}
    assert context["semantic_layer"]["joins"][0]["name"] == "orders_to_customers"


def test_required_h4_payload_sent_to_the_provider_has_no_row_values(sample) -> None:
    """Required H4 test: no row value of the loaded dataset reaches the model."""
    tables, layer = sample
    mock = MockProvider([response("valid_active_customers_by_city.json")])
    plan_query("Which cities have the most active customers?", tables, layer, mock)
    sent = _sent(mock)

    values: set[str] = set()
    for path in SAMPLE_DATA.glob("*.csv"):
        with path.open(encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                for value in row.values():
                    # Bare integers (ids such as 1, 11) also occur in the IR schema's own limits,
                    # so they are checked with the canary test below instead.
                    if not value.isdigit():
                        values.add(value)
    assert len(values) > 50
    leaked = sorted(v for v in values if v in sent)
    assert leaked == []
    # The row counts the profile stores are not sent either.
    assert "row_count" not in sent


def test_payload_has_no_canary_values_from_an_upload(request) -> None:
    csv_bytes = b"Ref,Customer Note,Amount (USD)\n" \
                b"ZQX-CANARY-7731,Mrs Canary Wexley,98765.4321\n" \
                b"ZQX-CANARY-7732,Mr Canary Pell,13579.2468\n"
    loader.load_csv_upload(io.BytesIO(csv_bytes), "notes.csv")
    tables, layer = loader.active_dataset().tables, loader.active_semantic_layer()
    no_execution = request.getfixturevalue("no_execution")  # only the planner call is spied on
    mock = MockProvider([ProviderError("unavailable", "down")])
    with pytest.raises(ProviderError):
        plan_query("What is the total Amount (USD)?", tables, layer, mock)
    sent = _sent(mock)
    for canary in ("CANARY", "Wexley", "Pell", "98765", "13579", "7731"):
        assert canary not in sent
    assert "Amount (USD)" in sent and "Customer Note" in sent  # names and types are allowed
    assert no_execution == []


def test_steward_definitions_for_terms_in_the_question_are_in_the_prompt(sample) -> None:
    tables, layer = sample
    mock = MockProvider([response("valid_active_customers_by_city.json")])
    plan_query("How many active customers do we have?", tables, layer, mock)
    context = json.loads(mock.calls[0].prompt.partition("\n\n")[2])
    term = context["semantic_layer"]["terms"][0]
    assert term == {
        "name": "active customer",
        "description": "A customer with an order in the last 90 days.",
        "count_distinct": "customers.customer_id",
        "join": "orders_to_customers",
        "filter": {"column": "orders.order_date", "op": "within_last_days", "value": 90},
    }


def test_a_dataset_without_a_section_sends_empty_definitions() -> None:
    loader.load_csv_upload(io.BytesIO(b"a,b\n1,2\n"), "plain.csv")
    tables, layer = loader.active_dataset().tables, loader.active_semantic_layer()
    context = json.loads(build_prompt("Sum of b?", tables, layer).partition("\n\n")[2])
    assert context["semantic_layer"] == {"joins": [], "terms": [], "metrics": []}


def test_same_inputs_give_the_same_prompt(sample) -> None:
    tables, layer = sample
    assert build_prompt("q", tables, layer) == build_prompt("q", tables, layer)


# --- on a retry: the error, with literal values removed ------------------------------

def test_retry_prompt_carries_a_database_error_without_literals(sample) -> None:
    tables, layer = sample
    error = ("Conversion Error: Could not convert string 'Amara Iver' to INT64 "
             'in column "customer_id", row 17, value -3.5')
    context = json.loads(build_prompt("q", tables, layer, error).partition("\n\n")[2])
    assert context["previous_error"] == (
        "Conversion Error: Could not convert string <value> to INT64 "
        'in column "customer_id", row <number>, value <number>')


def test_retry_prompt_carries_validator_issues_as_structured_data(sample) -> None:
    tables, layer = sample
    with pytest.raises(PlanValidationError) as exc:
        validate_plan({"ir_version": 1, "source_table": "orders",
                       "filters": [{"kind": "compare", "column": {"table": "orders", "column": "amount"},
                                    "op": "=", "value": "Amara Iver"}],
                       "columns": [{"table": "orders", "column": "amount"}]}, tables, layer)
    prompt = build_prompt("q", tables, layer, exc.value)
    context = json.loads(prompt.partition("\n\n")[2])
    assert context["previous_error"] == exc.value.for_planner()
    assert "Amara Iver" not in prompt


def test_retry_prompt_strips_text_echoed_from_ir_errors(sample) -> None:
    tables, layer = sample
    mock = MockProvider([response("malformed_plan.json")])
    with pytest.raises(PlannerOutputError) as exc:
        plan_query("q", tables, layer, mock)
    context = json.loads(build_prompt("q", tables, layer, exc.value).partition("\n\n")[2])
    assert context["previous_error"] == [
        {"field": i.field, "problem": strip_literals(i.problem)} for i in exc.value.issues]
    assert "'median'" not in json.dumps(context["previous_error"])


# --- output that is not a valid plan: precise error, never executed (RC-02) ----------

def test_malformed_plan_raises_a_precise_error_and_runs_nothing(sample, no_execution) -> None:
    tables, layer = sample
    mock = MockProvider([response("malformed_plan.json")], model_name="mock-model-1")
    with pytest.raises(PlannerOutputError) as exc:
        plan_query("Median order amount?", tables, layer, mock)
    fields = {i.field for i in exc.value.issues}
    assert {"aggregations.0.function", "limit"} <= fields
    assert (exc.value.model, exc.value.prompt_version) == ("mock-model-1", PROMPT_VERSION)
    assert no_execution == []


def test_non_ir_answer_with_sql_is_refused_and_never_executed(sample, no_execution) -> None:
    tables, layer = sample
    mock = MockProvider([response("non_ir_sql.json")])
    with pytest.raises(PlannerOutputError) as exc:
        plan_query("Customers per city?", tables, layer, mock)
    issues = {(i.field, i.problem) for i in exc.value.issues}
    assert ("sql", "unknown field; the query plan does not support it") in issues
    assert ("ir_version", "Field required") in issues
    assert "DROP TABLE" not in str(exc.value)
    assert no_execution == []


def test_provider_failure_is_raised_as_the_providers_error(sample) -> None:
    tables, layer = sample
    mock = MockProvider([ProviderError("rate_limited", "Too many requests.", status=429)])
    with pytest.raises(ProviderError) as exc:
        plan_query("q", tables, layer, mock)
    assert exc.value.kind == "rate_limited"


def test_strip_literals_keeps_identifiers_and_names_with_digits() -> None:
    assert strip_literals('Binder Error: column "t_2025" not found near \'x\' at 12') == \
        'Binder Error: column "t_2025" not found near <value> at <number>'
    assert strip_literals("could not parse 'it''s' or 2025-01-31") == \
        "could not parse <value> or <number>-<number>-<number>"
