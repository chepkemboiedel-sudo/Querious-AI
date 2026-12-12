"""Issue #35 (TMP-25): the provenance builder (RC-19, US-05; H3, H5, H10).

Exact-count fixtures for single-table, filtered, grouped, top-N, joined and truncated results,
on a small synthetic copy of the sample's two tables (POLICY D-3). Every pipeline test uses the
mock provider (AR-11).
"""

from __future__ import annotations

import ast
import datetime as dt
import re
from pathlib import Path

import pytest

from app.audit.events import AuditStore
from app.llm.mock import MockProvider
from app.pipeline import loader, provenance, question
from app.pipeline.compiler import compile_plan
from app.pipeline.executor import NoActiveDatasetError, QueryDatabaseError, QueryResult, QueryTimeoutError, run_select
from app.pipeline.provenance import build_provenance
from app.pipeline.question import REASONS, run_question
from app.pipeline.sql_gate import UnsafeSQLError
from app.pipeline.validator import validate_plan

TODAY = dt.date(2026, 12, 10)
CLEAR = {"ambiguous": False, "alternatives": []}

CUSTOMERS = ("customer_id,customer_name,city,segment,signup_date\n"
             "1,Name A,City 1,Retail,2025-01-01\n"
             "2,Name B,City 2,Retail,2025-01-02\n"
             "3,Name C,City 3,Small business,2025-01-03\n")
# Five orders; order 104 has no customer, so an inner join leaves it out.
ORDERS = ("order_id,customer_id,order_date,category,status,amount\n"
          "100,1,2026-11-10,Home,completed,10\n"
          "101,1,2026-11-11,Toys,completed,20\n"
          "102,2,2026-11-12,Home,returned,30\n"
          "103,3,2026-11-13,Garden,completed,40\n"
          "104,9,2026-11-14,Toys,completed,50\n")


@pytest.fixture
def data(tmp_path, monkeypatch):
    folder = tmp_path / "sample"
    folder.mkdir()
    (folder / "customers.csv").write_text(CUSTOMERS, encoding="utf-8")
    (folder / "orders.csv").write_text(ORDERS, encoding="utf-8")
    monkeypatch.setattr(loader, "SAMPLE_DIR", folder)
    loader.load_sample()


def col(table: str, column: str) -> dict:
    return {"table": table, "column": column}


AMOUNT, CATEGORY, STATUS = col("orders", "amount"), col("orders", "category"), col("orders", "status")
ORDER_DATE, CITY = col("orders", "order_date"), col("customers", "city")
JOIN = ["orders_to_customers"]
COMPLETED = {"kind": "compare", "column": STATUS, "op": "=", "value": "completed"}


def agg(function: str, column: dict | None = AMOUNT, alias: str = "total") -> dict:
    measure = {"kind": "aggregate", "function": function, "alias": alias}
    if column is not None:
        measure["column"] = column
    return measure


def plan(**parts) -> dict:
    return {"ir_version": 1, "source_table": "orders", **parts}


COUNT = plan(aggregations=[agg("count", None, "orders")])
FILTERED = plan(aggregations=[agg("count", None, "orders")], filters=[COMPLETED])
GROUPED = plan(columns=[CATEGORY], aggregations=[agg("sum")], group_by=[CATEGORY])
TOP_1 = {**GROUPED, "order_by": [{"alias": "total", "direction": "desc"}], "limit": 1}
JOINED = plan(joins=JOIN, columns=[CITY], aggregations=[agg("sum")], group_by=[CITY])
JOINED_FILTERED = plan(joins=JOIN, aggregations=[agg("sum")],
                       filters=[{"kind": "compare", "column": CITY, "op": "=", "value": "City 1"}])
TERM = {"ir_version": 1, "source_table": "customers",
        "aggregations": [{"kind": "term", "name": "active customer", "alias": "active"}]}


def build(raw: dict, result: QueryResult | None = None, dataset=None, today: dt.date = TODAY):
    summary = loader.active_dataset()
    layer = loader.active_semantic_layer()
    validated = validate_plan(raw, summary.tables, layer)
    compiled = compile_plan(validated, layer, today=today)
    return build_provenance(validated, compiled, result or run_select(compiled.sql), dataset or summary)


def fake(rows: int, truncated: bool) -> QueryResult:
    return QueryResult(columns=("category", "total"), rows=[("x", 1.0)] * rows, row_count=rows,
                       truncated=truncated, elapsed_ms=1, purpose="answer")


# --- exact counts (RC-19) ---------------------------------------------------------------------

@pytest.mark.parametrize(("raw", "considered", "returned"), [
    (COUNT, 5, 1),        # single table
    (FILTERED, 4, 1),     # filtered: one order is returned
    (GROUPED, 5, 3),      # grouped: three categories
    (TOP_1, 5, 1),        # top-N: rows considered is not the result length
])
def test_rows_considered_is_the_input_count_before_grouping_or_top_n(data, raw, considered, returned) -> None:
    built = build(raw)
    assert (built.rows_considered, built.returned_rows, built.truncated) == (considered, returned, False)
    assert built.contributing_rows is None and built.complete


def test_a_top_n_answer_is_not_counted_from_its_result(data) -> None:
    built = build(TOP_1)
    assert built.returned_rows == 1 and built.rows_considered == 5


def test_a_join_records_rows_considered_and_each_source_contributing_rows(data) -> None:
    built = build(JOINED)
    # Order 104 has no customer: the inner join keeps 4 orders, from 3 customers.
    assert (built.rows_considered, built.returned_rows) == (4, 3)
    assert built.contributing_rows == [{"table": "orders", "rows": 4}, {"table": "customers", "rows": 3}]
    assert built.joins == [{"name": "orders_to_customers", "left": "orders.customer_id",
                            "right": "customers.customer_id"}]


def test_a_filter_on_the_joined_table_is_counted_after_the_join(data) -> None:
    built = build(JOINED_FILTERED)
    assert built.rows_considered == 2
    assert built.contributing_rows == [{"table": "orders", "rows": 2}, {"table": "customers", "rows": 1}]


def test_returned_rows_and_display_truncation_are_recorded_separately(data) -> None:
    built = build(GROUPED, result=fake(3, truncated=True))
    assert (built.rows_considered, built.returned_rows, built.truncated) == (5, 3, True)


# --- what the answer used -----------------------------------------------------------------------

def test_sources_fingerprint_and_columns_including_filter_and_join_columns(data) -> None:
    summary = loader.active_dataset()
    built = build(JOINED_FILTERED)
    assert built.dataset_fingerprint == summary.fingerprint
    assert built.sources == [{"dataset": summary.name, "kind": "sample", "table": "orders"},
                             {"dataset": summary.name, "kind": "sample", "table": "customers"}]
    assert built.columns == ["customers.city", "customers.customer_id", "orders.amount", "orders.customer_id"]


def test_predicates_and_date_boundaries(data) -> None:
    raw = plan(aggregations=[agg("sum")], filters=[
        COMPLETED,
        {"kind": "relative_date", "column": ORDER_DATE, "last": 30, "unit": "day"},
        {"kind": "between", "column": ORDER_DATE, "low": "2026-11-01", "high": "2026-11-30"}])
    built = build(raw)
    assert [p["source"] for p in built.predicates] == ["filters.0", "filters.1", "filters.2"]
    assert built.predicates[0] == {"source": "filters.0", "applies_to": "rows considered", **COMPLETED}
    assert built.date_boundaries == [
        {"source": "filters.1", "applies_to": "rows considered", "start": "2026-11-10", "end": "2026-12-10"},
        {"source": "filters.2", "applies_to": "rows considered", "start": "2026-11-01", "end": "2026-11-30"}]
    assert "orders.status" in built.columns and "orders.order_date" in built.columns


@pytest.mark.parametrize(("op", "start", "end"), [
    (">", "2026-11-12", None), (">=", "2026-11-12", None),
    ("<", None, "2026-11-12"), ("<=", None, "2026-11-12"),
    ("=", "2026-11-12", "2026-11-12"),
])
def test_a_comparison_on_a_date_column_is_a_date_boundary(data, op, start, end) -> None:
    built = build(plan(aggregations=[agg("count", None)],
                       filters=[{"kind": "compare", "column": ORDER_DATE, "op": op, "value": "2026-11-12"}]))
    assert built.date_boundaries == [{"source": "filters.0", "applies_to": "rows considered",
                                      "start": start, "end": end}]


def test_a_not_equal_date_or_a_comparison_on_another_column_is_no_boundary(data) -> None:
    built = build(plan(aggregations=[agg("count", None)], filters=[
        {"kind": "compare", "column": ORDER_DATE, "op": "!=", "value": "2026-11-12"},
        {"kind": "compare", "column": AMOUNT, "op": ">", "value": 15}]))
    assert built.date_boundaries == []


TERM_LABEL = "the measure of term 'active customer'"


def test_a_term_records_its_definition_labelled_as_applying_to_its_measure(data) -> None:
    built = build(TERM)
    [predicate] = built.predicates
    assert (predicate["source"], predicate["applies_to"], predicate["column"]) == (
        "term 'active customer'", TERM_LABEL, "orders.order_date")
    [boundary] = built.date_boundaries
    assert (boundary["source"], boundary["applies_to"]) == ("term 'active customer'", TERM_LABEL)
    assert built.complete


def test_rows_considered_does_not_apply_a_term_filter(data) -> None:
    # Owner decision on #35 (2a): rows considered is after joins and the plan's own filters. On
    # this date every order is outside the term's 90-day window, so the term counts no one,
    # yet the four joined orders are still the rows considered.
    later = dt.date(2027, 2, 20)
    layer = loader.active_semantic_layer()
    validated = validate_plan(TERM, loader.active_dataset().tables, layer)
    answer = run_select(compile_plan(validated, layer, today=later).sql)
    assert answer.rows == [(0,)]
    built = build(TERM, today=later)
    assert built.rows_considered == 4


def test_a_between_on_a_non_date_column_is_a_predicate_not_a_date_boundary(data) -> None:
    built = build(plan(aggregations=[agg("count", None)],
                       filters=[{"kind": "between", "column": AMOUNT, "low": 10, "high": 30}]))
    assert built.date_boundaries == [] and built.rows_considered == 3


# --- incomplete provenance (blocks release) ------------------------------------------------------

def broken_helper(monkeypatch, error: Exception | None = None) -> None:
    def broken(sql, **kwargs):
        raise error or QueryDatabaseError("IOException", "x")

    monkeypatch.setattr(provenance, "run_helper_select", broken)


@pytest.mark.parametrize("error", [
    QueryDatabaseError("IOException", "x"),
    QueryTimeoutError(15),
    UnsafeSQLError("refused"),          # the gate refused the count
    NoActiveDatasetError("none"),
])
def test_a_count_that_cannot_run_makes_provenance_incomplete(data, monkeypatch, error) -> None:
    broken_helper(monkeypatch, error)
    built = build(JOINED)
    assert not built.complete and built.missing == ["rows considered", "contributing rows per source"]
    assert built.rows_considered is None and built.contributing_rows is None


def test_a_table_with_its_own_rowid_column_is_not_counted_per_source(data, execution_spy) -> None:
    from dataclasses import replace

    from app.pipeline.schema_profile import ColumnProfile

    summary = loader.active_dataset()
    tables = [replace(t, columns=[*t.columns, ColumnProfile("RowId", "BIGINT")]) if t.name == "orders" else t
              for t in summary.tables]
    built = build(JOINED, dataset=replace(summary, tables=tables))
    assert not built.complete and built.missing == ["contributing rows per source"]
    assert built.rows_considered == 4 and built.contributing_rows is None
    assert not any("rowid" in sql.lower() for p, sql in execution_spy.statements if p == "helper")


def test_a_missing_fingerprint_makes_provenance_incomplete(data) -> None:
    from dataclasses import replace

    built = build(COUNT, dataset=replace(loader.active_dataset(), fingerprint=""))
    assert not built.complete and built.missing == ["dataset fingerprint"]


def test_incomplete_provenance_stops_the_answer_honestly(data, monkeypatch) -> None:
    broken_helper(monkeypatch)
    mock = MockProvider([CLEAR, COUNT])
    outcome = run_question("q-prov-x", "How many orders?", mock, today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "provenance_incomplete"
    assert outcome.failure.message == REASONS["provenance_incomplete"]
    assert not re.search(r"\d", outcome.failure.message)  # H5: no number
    assert outcome.attempts == 1 and len(mock.calls) == 2  # not a correction signal: no retry
    [event] = [s.event for s in AuditStore().read("q-prov-x") if s.event.event_type == "provenance"]
    assert event.complete is False and event.missing == ["rows considered"]
    errors = [s.event for s in AuditStore().read("q-prov-x") if s.event.event_type == "error"]
    assert errors[-1].message == "Provenance is incomplete: rows considered."


def test_an_error_inside_the_builder_still_records_incomplete_provenance(data, monkeypatch) -> None:
    def broken(*args):
        raise ValueError("unexpected")

    monkeypatch.setattr(question, "PROVENANCE_BUILDER", broken)
    outcome = run_question("q-prov-e", "How many orders?", MockProvider([CLEAR, COUNT]), today=TODAY)
    assert outcome.answer is None and outcome.failure.reason == "provenance_incomplete"
    [event] = [s.event for s in AuditStore().read("q-prov-e") if s.event.event_type == "provenance"]
    assert event.complete is False and event.missing == ["provenance could not be built (ValueError)"]
    assert event.returned_rows == 1


# --- in the pipeline: matches the audit record (H10) ----------------------------------------------

RICH = plan(joins=JOIN, columns=[CITY], aggregations=[agg("sum")], group_by=[CITY], filters=[
    COMPLETED, {"kind": "relative_date", "column": ORDER_DATE, "last": 60, "unit": "day"}])


@pytest.mark.parametrize("raw", [RICH, TERM])
def test_predicates_and_date_boundaries_match_the_audit_record(data, raw) -> None:
    outcome = run_question("q-prov-m", "Question?", MockProvider([CLEAR, raw]), today=TODAY)
    assert outcome.answer is not None
    events = {s.event.event_type: s.event for s in AuditStore().read("q-prov-m")}
    prov, compiled = events["provenance"], events["compiled_query"]
    rows = [{k: v for k, v in p.items() if k not in ("source", "applies_to")}
            for p in prov.predicates if p["applies_to"] == "rows considered"]
    assert rows == compiled.plan["filters"] and len(rows) == len(raw.get("filters", []))
    terms = [p for p in prov.predicates if p["applies_to"] != "rows considered"]
    assert len(terms) == (1 if raw is TERM else 0)
    resolved = [{"source": b["source"], "start": b["start"], "end": b["end"]} for b in prov.date_boundaries
                if b["source"] in {d["source"] for d in compiled.resolved_dates}]
    assert resolved == [{"source": d["source"], "start": d["start"], "end": d["end"]} for d in compiled.resolved_dates]
    assert resolved  # each fixture has a resolved relative date

def test_provenance_is_recorded_and_matches_the_audit_record(data, execution_spy) -> None:
    outcome = run_question("q-prov", "Total by city?", MockProvider([CLEAR, JOINED]), today=TODAY)
    assert outcome.answer is not None
    events = {s.event.event_type: s.event for s in AuditStore().read("q-prov")}
    prov, compiled, execution = events["provenance"], events["compiled_query"], events["execution"]
    assert prov.complete and prov.missing == []
    assert (prov.returned_rows, prov.truncated) == (execution.row_count, execution.truncated)
    assert [{k: v for k, v in p.items() if k != "source"} for p in prov.predicates] == compiled.plan["filters"]
    assert all(f'"{s["table"]}"' in compiled.sql for s in prov.sources)
    assert all(f'"{c.split(".")[0]}"."{c.split(".")[1]}"' in compiled.sql for c in prov.columns)
    assert prov.dataset_fingerprint == events["question"].dataset_fingerprint
    assert (prov.rows_considered, prov.contributing_rows) == (4, [{"table": "orders", "rows": 4},
                                                                  {"table": "customers", "rows": 3}])
    # The count queries went through the executor's gate as helper SELECTs (RC-23).
    helpers = [sql for purpose, sql in execution_spy.statements if purpose == "helper"]
    assert any("rowid" in sql for sql in helpers)


def test_only_the_released_attempt_gets_provenance(data) -> None:
    # The first plan fails a check (adding up an identifier); only the corrected attempt is released.
    bad = plan(columns=[CATEGORY], aggregations=[agg("sum", col("orders", "order_id"))], group_by=[CATEGORY])
    outcome = run_question("q-prov-2", "Total by category?", MockProvider([CLEAR, bad, GROUPED]), today=TODAY)
    assert outcome.answer is not None and outcome.attempts == 2
    assert [s.event.attempt for s in AuditStore().read("q-prov-2") if s.event.event_type == "provenance"] == [2]


def test_the_builder_calls_no_model() -> None:
    tree = ast.parse(Path(provenance.__file__).read_text(encoding="utf-8"))
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not any(m.startswith(("app.llm", "app.pipeline.planner", "app.pipeline.ambiguity")) for m in modules)
    assert question.PROVENANCE_BUILDER is build_provenance


# --- the v6 event (ADR 0005) -------------------------------------------------------------------

def test_the_provenance_event_round_trips_and_older_rows_still_read(tmp_path) -> None:
    from app.audit.events import EVENT_SCHEMA_VERSION, ProvenanceEvent, QuestionEvent

    store = AuditStore(tmp_path / "audit.sqlite")
    store.append(QuestionEvent(question_id="q", question="hi", schema_version=5))
    event = ProvenanceEvent(question_id="q", attempt=1, sources=[{"dataset": "d", "kind": "sample", "table": "orders"}],
                            dataset_fingerprint="f", columns=["orders.amount"], rows_considered=5,
                            returned_rows=1, truncated=False, complete=True)
    store.append(event)
    old, back = (s.event for s in store.read("q"))
    assert old.schema_version == 5 and old.question == "hi"
    assert back == event and back.schema_version == EVENT_SCHEMA_VERSION >= 6
    with pytest.raises(ValueError):
        ProvenanceEvent(question_id="q", returned_rows=-1, truncated=False, complete=True)
