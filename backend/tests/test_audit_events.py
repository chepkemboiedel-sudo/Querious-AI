"""The append-only SQLite audit store (TMP-06; RC-09, RC-22, DD-10, H10, H12)."""

from __future__ import annotations

import ast
import datetime as dt
import inspect
import json
import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.audit import events
from app.audit.events import (
    EVENT_SCHEMA_VERSION,
    AuditStore,
    CheckResultEvent,
    ErrorEvent,
    PlanAttemptEvent,
    QuestionEvent,
    UnknownEvent,
    default_audit_path,
)

APP_DIR = Path(__file__).resolve().parents[1] / "app"
PLAN = {"ir_version": 1, "source_table": "orders", "columns": [{"table": "orders", "column": "amount"}]}


@pytest.fixture
def store(tmp_path: Path) -> AuditStore:
    return AuditStore(tmp_path / "audit.sqlite")


def one_question(store: AuditStore, qid: str = "q-1") -> list:
    """A question with a failed first attempt and a passing second attempt."""
    written = [
        QuestionEvent(question_id=qid, question="Revenue by region last quarter?"),
        PlanAttemptEvent(question_id=qid, attempt=1, plan=PLAN),
        ErrorEvent(question_id=qid, attempt=1, stage="validation",
                   message="column region_name does not exist"),
        PlanAttemptEvent(question_id=qid, attempt=2, plan=PLAN),
        CheckResultEvent(question_id=qid, attempt=2, check="row_count", passed=True),
    ]
    for event in written:
        store.append(event)
    return written


# --- location ----------------------------------------------------------------------------

def test_store_is_a_local_sqlite_file_in_the_data_folder(data_dir: Path) -> None:
    store = AuditStore()
    assert store.path == data_dir / "audit.sqlite" == default_audit_path()
    store.append(QuestionEvent(question_id="q", question="hi"))
    assert store.path.is_file()
    with sqlite3.connect(store.path) as connection:  # it really is SQLite
        assert connection.execute("SELECT count(*) FROM audit_events").fetchone() == (1,)


# --- versioned model ---------------------------------------------------------------------

def test_events_carry_a_schema_version_and_utc_timestamp(store: AuditStore) -> None:
    stored = store.append(QuestionEvent(question_id="q", question="hi"))
    event = store.read("q")[0].event
    assert event.schema_version == EVENT_SCHEMA_VERSION == 1
    assert event.timestamp.utcoffset() == dt.timedelta(0)
    assert event == stored.event


def test_events_reject_unknown_fields_and_naive_timestamps() -> None:
    with pytest.raises(ValidationError):
        QuestionEvent(question_id="q", question="hi", sql="DROP TABLE x")
    with pytest.raises(ValidationError):
        QuestionEvent(question_id="q", question="hi", timestamp=dt.datetime(2026, 1, 1))
    with pytest.raises(ValidationError):
        PlanAttemptEvent(question_id="q", attempt=-1)
    with pytest.raises(ValidationError):
        QuestionEvent(question_id="", question="hi")


# --- append and ordered read -------------------------------------------------------------

def test_events_read_back_in_the_order_written(store: AuditStore) -> None:
    written = one_question(store)
    read = store.read("q-1")
    assert [s.event for s in read] == written
    assert [s.sequence for s in read] == sorted(s.sequence for s in read)


def test_events_are_keyed_by_question_and_attempt(store: AuditStore) -> None:
    one_question(store, "q-1")
    one_question(store, "q-2")
    store.append(QuestionEvent(question_id="q-3", question="another"))

    q1 = store.read("q-1")
    assert {s.event.question_id for s in q1} == {"q-1"}
    assert [s.event.attempt for s in q1] == [0, 1, 1, 2, 2]
    attempt_1 = store.read("q-2", attempt=1)
    assert [s.event.event_type for s in attempt_1] == ["plan_attempt", "error"]
    assert all(s.event.question_id == "q-2" and s.event.attempt == 1 for s in attempt_1)
    assert store.read("nobody") == []
    assert len(store.read_all()) == 11


def test_timestamps_are_kept_exactly(store: AuditStore) -> None:
    moment = dt.datetime(2026, 12, 5, 9, 30, 15, 123456, tzinfo=dt.timezone(dt.timedelta(hours=3)))
    store.append(QuestionEvent(question_id="q", question="hi", timestamp=moment))
    assert store.read("q")[0].event.timestamp == moment


def test_reading_before_anything_is_written_creates_no_file(store: AuditStore) -> None:
    assert store.read("q") == []
    assert store.read_all() == []
    assert not store.path.exists()


# --- base event types --------------------------------------------------------------------

def test_base_event_types_round_trip(store: AuditStore) -> None:
    written = one_question(store)
    types = [s.event.event_type for s in store.read("q-1")]
    assert types == ["question", "plan_attempt", "error", "plan_attempt", "check_result"]
    assert store.read("q-1")[1].event.plan == PLAN
    assert [s.event for s in store.read("q-1")] == written


# --- extensible without breaking old events ----------------------------------------------

def test_unknown_event_types_are_kept_not_dropped(store: AuditStore) -> None:
    store.append(QuestionEvent(question_id="q", question="hi"))
    # A row as a later version might write it: a new type, a newer schema version.
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "INSERT INTO audit_events (question_id, attempt, event_type, schema_version, timestamp, data)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            ("q", 1, "provenance", 2, "2026-12-05T10:00:00+00:00", json.dumps({"rows_considered": 42})),
        )
        connection.execute(
            "INSERT INTO audit_events (question_id, attempt, event_type, schema_version, timestamp, data)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            ("q", 1, "check_result", 2, "2026-12-05T10:00:01+00:00",
             json.dumps({"check": "c", "passed": True, "detail": None, "applicability": "high"})),
        )
    read = store.read("q")
    assert read[0].event.event_type == "question"
    assert isinstance(read[1].event, UnknownEvent)
    assert read[1].event.event_type == "provenance"
    assert read[1].event.data == {"rows_considered": 42}
    assert isinstance(read[2].event, UnknownEvent)  # newer version of a known type
    assert read[2].event.data["applicability"] == "high"


def test_old_events_stay_readable_when_a_type_gains_an_optional_field(store: AuditStore) -> None:
    # A version-1 check_result written without the optional "detail" field.
    store.append(QuestionEvent(question_id="q", question="hi"))
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "INSERT INTO audit_events (question_id, attempt, event_type, schema_version, timestamp, data)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            ("q", 1, "check_result", 1, "2026-12-05T10:00:00+00:00",
             json.dumps({"check": "row_count", "passed": False})),
        )
    event = store.read("q")[1].event
    assert isinstance(event, CheckResultEvent)
    assert event.detail is None and event.passed is False


# --- persistence -------------------------------------------------------------------------

def test_records_survive_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "audit.sqlite"
    written = one_question(AuditStore(path))
    del written[0:0]
    restarted = AuditStore(path)  # a new store object, as after a restart
    assert [s.event for s in restarted.read("q-1")] == written
    restarted.append(QuestionEvent(question_id="q-1", question="follow-up"))
    assert len(AuditStore(path).read("q-1")) == 6


# --- append-only -------------------------------------------------------------------------

def test_store_exposes_only_append_and_read() -> None:
    public = {name for name, _ in inspect.getmembers(AuditStore) if not name.startswith("_")}
    assert public == {"append", "read", "read_all", "path"}


def test_no_update_or_delete_path_exists_in_the_module() -> None:
    source = inspect.getsource(events).upper()
    for statement in ("UPDATE AUDIT_EVENTS", "DELETE FROM", "DROP ", "INSERT OR REPLACE", "REPLACE INTO"):
        assert statement not in source, statement


@pytest.mark.parametrize("statement", [
    "UPDATE audit_events SET data = '{}'",
    "DELETE FROM audit_events",
    "INSERT OR REPLACE INTO audit_events (sequence, question_id, attempt, event_type,"
    " schema_version, timestamp, data) VALUES (1, 'q-1', 0, 'question', 1, 't', '{}')",
])
def test_database_refuses_changes_to_written_events(store: AuditStore, statement: str) -> None:
    written = one_question(store)
    with sqlite3.connect(store.path) as connection:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            connection.execute(statement)
    assert [s.event for s in store.read("q-1")] == written


# --- only audit opens SQLite -------------------------------------------------------------

def test_only_the_audit_package_imports_sqlite() -> None:
    offenders = []
    for path in APP_DIR.rglob("*.py"):
        rel = path.relative_to(APP_DIR).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            if any(n.split(".")[0] in {"sqlite3", "aiosqlite", "sqlalchemy"} for n in names) \
                    and not rel.startswith("audit/"):
                offenders.append(rel)
    assert offenders == []


def test_audit_does_not_import_the_pipeline() -> None:
    for path in (APP_DIR / "audit").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("app.pipeline"), path.name
            if isinstance(node, ast.Import):
                assert not any(a.name.startswith("app.pipeline") for a in node.names), path.name
