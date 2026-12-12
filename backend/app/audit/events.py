"""The audit event model and its append-only SQLite store 🔒 (ARCHITECTURE.md Section 5; RC-09, RC-22, DD-10, H10).

Every pipeline step records what happened as an event. History, provenance and the
correction replay are later read back from these events, never reconstructed by a model
(H10, AR-7).

**Events.** Each event has a ``question_id``, an ``attempt`` number (``0`` for events about
the question as a whole, ``1``-``3`` for planning attempts), a UTC timestamp, an
``event_type`` and the ``schema_version`` it was written with. The base types are:

- ``question``: the question that was asked;
- ``plan_attempt``: the plan drafted in one attempt;
- ``error``: an error in one stage of an attempt (validation, database, ...);
- ``check_result``: one result check and whether it passed.

Version 2 (ADR 0001, Issue #23) adds, only as new types and fields with defaults:

- ``question.dataset_fingerprint`` and ``plan_attempt.model`` / ``plan_attempt.prompt_version``;
- ``compiled_query``: the SQL compiled from the validated plan, the plan with its relative
  dates resolved, the dates used and the semantic-layer version;
- ``execution``: what the run returned, as metadata only (column names, row count,
  truncation, time). Row values are never stored in an event.

Version 3 (ADR 0002, Issue #26) adds two types, for the ambiguity check (RC-20, US-04):

- ``clarification``: whether the user was asked to choose, the schema-valid alternatives
  shown (each as its structured interpretation and its templated description), the issues
  of each alternative that was dropped, the model identifier and the prompt version;
- ``clarification_choice``: the alternative the user chose (or none: "None of these,
  rephrase"), and whether it passed revalidation before planning.

Version 4 (ADR 0003, Issue #28) adds two fields with defaults to ``check_result``, for the
base result checks (RC-03, RISK-02):

- ``outcome``: ``passed``, ``failed``, ``warning`` or ``unavailable`` (``null`` on older rows);
- ``config_version``: the version of the check configuration that produced it.

``passed`` stays, true for ``passed`` and ``warning``.

Version 5 (ADR 0004, Issue #31) adds one type, for the risk classifier (RC-18, US-11):

- ``risk_classification``: one per validated plan, so every corrected plan is classified again.
  It holds the risk class, the RC-18 rules that applied, each registry check with whether it
  applies, is mandatory and is built yet, and the risk-policy and check-registry versions.

Version 6 (ADR 0005, Issue #35) adds one type, for the provenance builder (RC-19, US-05):

- ``provenance``: one per released answer, built from the plan and execution metadata. It
  holds the sources and dataset fingerprint, the columns used, the joins, the applied
  predicates and date boundaries, the rows considered (after joins and filters, before
  grouping or top-N), each source's contributing rows for a join, the returned rows and
  truncation, and whether it is complete (with what is missing).

Version 7 (ADR 0006, Issue #34) adds one type, for the trust policy (RC-17, US-05):

- ``trust_assessment``: one per attempt that reaches the release decision. It holds the
  verification-support level (``high``, ``medium``, ``low`` or ``not_available``), its templated
  reasons, what blocked it (if anything), the signals it was computed from, and the trust-policy
  version. No percentage or score.

Version 8 (ADR 0007, Issue #37) completes the RC-09 record, with new fields that have defaults
and five new types:

- ``question.semantic_version``, ``question.semantic_format_version`` and ``question.ir_version``:
  the semantic-layer and plan-schema versions the question was asked against;
- ``capability``: the plan validator and capability gate's result for one attempt (supported,
  or the issues that stopped it);
- ``attempt_outcome``: how one attempt ended, for the correction replay (RC-22): ``not_executed``,
  ``executed_failed_checks`` or ``answer_released``;
- ``answer``: the released answer as the user saw it (the result summary): its templated text,
  its follow-up questions, and the result's columns and rows. This is the only event that holds result values. They stay
  in the local file and are never sent to the model (H4, POLICY D-1). Reopening an answer reads
  it from here and never reruns the query (POLICY P-7);
- ``outcome``: how the question ended (answered, empty, clarify or failed), with the failure
  reason and message, for history;
- ``feedback``: the user's rating, ``correct`` or ``incorrect`` (US-09, POLICY P-7). A new rating is
  a new event; the latest one counts.

Older rows read back with the new fields at their defaults.

**Extending.** A new event type is a new model added to :data:`AuditEvent`; a new field on
an existing type must have a default. Old rows keep their ``schema_version`` and stay
readable. A row whose type this code does not know, or that was written by a newer schema
version, is read back as :class:`UnknownEvent` with its data kept, never dropped or rejected.

**Append-only.** :class:`AuditStore` has only :meth:`~AuditStore.append` and the read
methods. The SQLite table also has triggers that abort any ``UPDATE`` or ``DELETE``.
History is kept until the user deletes the file (POLICY D-4).

**Local.** The store is one SQLite file, ``audit.sqlite``, in the local data folder
(``data/``, or ``QUERIOUS_DATA_DIR``), which is not committed (H12, AR-9). ``app.audit`` is
the only package that opens SQLite (ARCHITECTURE Section 4).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, Literal, Union

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

EVENT_SCHEMA_VERSION = 8

# Same folder as the dataset (app.pipeline.storage). Read here directly because the audit
# package does not import the pipeline (ARCHITECTURE Section 4).
DATA_DIR_ENV = "QUERIOUS_DATA_DIR"
AUDIT_DB_NAME = "audit.sqlite"
_REPO_ROOT = Path(__file__).resolve().parents[3]

Text = Annotated[str, StringConstraints(min_length=1)]


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class _EventBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = Field(default=EVENT_SCHEMA_VERSION, ge=1)
    question_id: Text
    attempt: int = Field(default=0, ge=0)
    timestamp: AwareDatetime = Field(default_factory=_utc_now)


class QuestionEvent(_EventBase):
    """A question was asked."""

    event_type: Literal["question"] = "question"
    question: Text
    dataset_fingerprint: str | None = None  # v2
    semantic_version: str | None = None         # v8: the active semantic-layer section's version
    semantic_format_version: int | None = None  # v8: the semantic_layer.yaml format version
    ir_version: int | None = None               # v8: the query-plan schema version


class PlanAttemptEvent(_EventBase):
    """The plan drafted in one attempt, as JSON (the IR, ``app.pipeline.ir``)."""

    event_type: Literal["plan_attempt"] = "plan_attempt"
    plan: dict[str, Any] | None = None
    model: str | None = None           # v2: the model identifier (RC-09, POLICY E-3)
    prompt_version: str | None = None  # v2


class ErrorEvent(_EventBase):
    """An error in one stage of an attempt: a validation error, a database error, ..."""

    event_type: Literal["error"] = "error"
    stage: Text
    message: Text


class CheckResultEvent(_EventBase):
    """One result check and whether it passed. v4: its one ``outcome`` and the config version."""

    event_type: Literal["check_result"] = "check_result"
    check: Text
    passed: bool
    detail: str | None = None
    outcome: Literal["passed", "failed", "warning", "unavailable"] | None = None  # v4
    config_version: str | None = None  # v4


class CompiledQueryEvent(_EventBase):
    """v2: the ``SELECT`` compiled from the validated plan, and what it was compiled from."""

    event_type: Literal["compiled_query"] = "compiled_query"
    sql: Text
    plan: dict[str, Any]  # the validated plan with relative dates resolved
    today: str
    resolved_dates: list[dict[str, Any]] = Field(default_factory=list)
    semantic_version: str | None = None


class ExecutionEvent(_EventBase):
    """v2: what the run returned, as metadata only. Never row values (H4, POLICY D-1)."""

    event_type: Literal["execution"] = "execution"
    columns: list[str] = Field(default_factory=list)
    row_count: int = Field(ge=0)
    truncated: bool
    elapsed_ms: int = Field(ge=0)


class ClarificationEvent(_EventBase):
    """v3: the ambiguity check's outcome, before anything ran (RC-20, US-04, H7).

    ``alternatives`` are the schema-valid meanings shown to the user, in order; each holds an
    ``id``, its structured ``interpretation`` and its templated ``measure``, ``grouping`` and
    ``time_period`` text. ``rejected`` lists each dropped alternative's validation issues
    (names and codes only, never row values). ``ambiguous`` is true only when the user is asked
    to choose; ``model_flagged`` is the model's own answer, which may be true even when fewer
    than two valid meanings remained (US-13 measures clarification from it).
    """

    event_type: Literal["clarification"] = "clarification"
    ambiguous: bool
    model_flagged: bool
    alternatives: list[dict[str, Any]] = Field(default_factory=list)
    rejected: list[dict[str, Any]] = Field(default_factory=list)
    model: str | None = None
    prompt_version: str | None = None


class ClarificationChoiceEvent(_EventBase):
    """v3: the user's choice and its revalidation before planning (RC-20).

    ``choice`` is the chosen alternative's ``id``, or ``None`` for "None of these, rephrase",
    which runs nothing. ``valid`` says whether the choice passed revalidation (``None`` when
    there was no choice); ``issues`` holds the reasons it did not.
    """

    event_type: Literal["clarification_choice"] = "clarification_choice"
    choice: int | None = None
    interpretation: dict[str, Any] | None = None
    valid: bool | None = None
    issues: list[dict[str, Any]] = Field(default_factory=list)


class RiskClassificationEvent(_EventBase):
    """v5: the validated plan's risk class and its checks (RC-18, US-11; ADR 0004).

    ``rules`` lists each RC-18 rule that applied (``rule``, ``risk_class``, ``reason``); the class
    is the highest of them. ``checks`` lists every registry check (``check``, ``applicable``,
    ``mandatory``, ``implemented``, ``detail``, ``planned_in``). Names and fixed text only, never
    row values (H4). ``policy_version`` and ``registry_version`` name the rules and registry used.
    """

    event_type: Literal["risk_classification"] = "risk_classification"
    risk_class: Literal["low", "medium", "high"]
    rules: list[dict[str, Any]] = Field(default_factory=list)
    checks: list[dict[str, Any]] = Field(default_factory=list)
    policy_version: Text
    registry_version: Text


class ProvenanceEvent(_EventBase):
    """v6: which data the answer used, from the plan and execution metadata (RC-19, US-05; ADR 0005).

    ``sources`` (``dataset``, ``kind``, ``table``), ``dataset_fingerprint``, ``columns``
    (``table.column``), ``joins`` (``name``, ``left``, ``right``), ``predicates`` (each filter or
    term definition with its ``source`` and ``applies_to``), ``date_boundaries`` (``source``,
    ``applies_to``, ``start``, ``end``; an open end is ``null``), ``rows_considered`` (input rows
    after joins and the plan's own filters, before grouping or top-N; a term's filter applies
    only to its measure),
    ``contributing_rows`` (for a join: ``table`` and its distinct ``rows``), ``returned_rows``
    and ``truncated``. ``complete`` is false when a required part could not be recorded;
    ``missing`` names it. Filter values are the plan's own predicates; no result row is stored.
    """

    event_type: Literal["provenance"] = "provenance"
    sources: list[dict[str, Any]] = Field(default_factory=list)
    dataset_fingerprint: str | None = None
    columns: list[str] = Field(default_factory=list)
    joins: list[dict[str, Any]] = Field(default_factory=list)
    predicates: list[dict[str, Any]] = Field(default_factory=list)
    date_boundaries: list[dict[str, Any]] = Field(default_factory=list)
    rows_considered: int | None = Field(default=None, ge=0)
    contributing_rows: list[dict[str, Any]] | None = None
    returned_rows: int = Field(ge=0)
    truncated: bool
    complete: bool
    missing: list[str] = Field(default_factory=list)


class TrustAssessmentEvent(_EventBase):
    """v7: the verification-support level and why (RC-17, US-05; ADR 0006).

    ``level`` is ``high``, ``medium``, ``low`` or ``not_available``; ``reasons`` are the templated
    sentences shown with it, ending with the note that it is not a probability that the answer
    is correct; ``blocked_by`` names the signals that made it Not available; ``signals`` are the
    recorded inputs (interpretation, stages, attempt, each check's outcome and whether it is
    mandatory, truncation, provenance completeness). Never a percentage or a model score (H11).
    """

    event_type: Literal["trust_assessment"] = "trust_assessment"
    level: Literal["high", "medium", "low", "not_available"]
    reasons: list[str] = Field(default_factory=list)
    blocked_by: list[str] = Field(default_factory=list)
    signals: dict[str, Any] = Field(default_factory=dict)
    policy_version: Text


class CapabilityEvent(_EventBase):
    """v8: the validator and capability gate's result for one attempt's plan (RC-20, US-07; ADR 0007).

    ``supported`` is true when the plan passed. Otherwise ``issues`` lists why (``field``, ``code``,
    ``item``, ``problem``): names from the plan and fixed text, never row values (H4).
    """

    event_type: Literal["capability"] = "capability"
    supported: bool
    issues: list[dict[str, Any]] = Field(default_factory=list)


class AttemptOutcomeEvent(_EventBase):
    """v8: how one planning attempt ended, for the correction replay (RC-22, US-06; ADR 0007).

    ``label`` is ``not_executed`` (it stopped before its query reached the data),
    ``executed_failed_checks`` (its query ran, but the database refused it or a check stopped it)
    or ``answer_released``. ``reason`` is the fixed reason code (``answered`` when released).
    """

    event_type: Literal["attempt_outcome"] = "attempt_outcome"
    stage: Text
    reason: Text
    ran_query: bool
    label: Literal["not_executed", "executed_failed_checks", "answer_released"]


class AnswerEvent(_EventBase):
    """v8: the released answer as shown, the RC-09 result summary (US-08; ADR 0007).

    The templated text (``headline``, ``summary``, ``message``, ``how_i_read``, ``plan_steps``,
    ``terms``, ``chosen_meaning``), the up to three ``follow_ups`` shown with it (``question``,
    ``basis``; names only), and the result (``columns``, ``rows``, ``row_count``, ``truncated``). This is the only event with result values: they stay in the local audit file
    and never go to the model (H4, POLICY D-1). Reopening reads them here, with no rerun (P-7).
    """

    event_type: Literal["answer"] = "answer"
    status: Literal["answered", "empty"]
    headline: str | None = None
    summary: str | None = None
    message: str | None = None
    how_i_read: list[str] = Field(default_factory=list)
    plan_steps: list[str] = Field(default_factory=list)
    terms: list[dict[str, Any]] = Field(default_factory=list)
    chosen_meaning: dict[str, Any] | None = None
    follow_ups: list[dict[str, Any]] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    row_count: int = Field(ge=0)
    truncated: bool


class OutcomeEvent(_EventBase):
    """v8: how the question ended, for history (US-08; ADR 0007).

    ``state`` is ``answered``, ``empty``, ``clarify`` (waiting for the user's choice) or
    ``failed``; a failure adds its ``reason`` code, ``stage``, fixed ``message`` and ``rephrasing``.
    A clarified question has one ``outcome`` for the question and one after the choice; the
    latest one counts. Fixed text only, never a number from the data (H5).
    """

    event_type: Literal["outcome"] = "outcome"
    state: Literal["answered", "empty", "clarify", "failed"]
    reason: str | None = None
    stage: str | None = None
    message: str | None = None
    rephrasing: str | None = None
    tried: list[str] = Field(default_factory=list)
    attempts: int = Field(default=0, ge=0)
    queries_run: int = Field(default=0, ge=0)


class FeedbackEvent(_EventBase):
    """v8: the user's rating of an answer: "Correct" or "Flag an issue" (US-09, POLICY P-7; ADR 0007).

    Stored as ``correct`` or ``incorrect``. A new rating is a new event; the latest one counts.
    It never changes the answer, its evidence or its verification support.
    """

    event_type: Literal["feedback"] = "feedback"
    rating: Literal["correct", "incorrect"]


Event = Union[QuestionEvent, PlanAttemptEvent, ErrorEvent, CheckResultEvent, CompiledQueryEvent,
              ExecutionEvent, ClarificationEvent, ClarificationChoiceEvent, RiskClassificationEvent,
              ProvenanceEvent, TrustAssessmentEvent, CapabilityEvent, AttemptOutcomeEvent, AnswerEvent,
              OutcomeEvent, FeedbackEvent]

AuditEvent = Annotated[
    Event,
    Field(discriminator="event_type"),
]
_EVENT_ADAPTER: TypeAdapter[Any] = TypeAdapter(AuditEvent)
KNOWN_EVENT_TYPES = frozenset({"question", "plan_attempt", "error", "check_result", "compiled_query",
                               "execution", "clarification", "clarification_choice",
                               "risk_classification", "provenance", "trust_assessment", "capability",
                               "attempt_outcome", "answer", "outcome", "feedback"})


class UnknownEvent(BaseModel):
    """A stored event whose type this version does not know. Its data is kept as stored."""

    model_config = ConfigDict(frozen=True)

    schema_version: int
    question_id: str
    attempt: int
    timestamp: dt.datetime
    event_type: str
    data: dict[str, Any]


class StoredEvent(BaseModel):
    """An event as read back: its position in the log, and the event."""

    model_config = ConfigDict(frozen=True)

    sequence: int
    event: Union[Event, UnknownEvent]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    sequence       INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id    TEXT    NOT NULL,
    attempt        INTEGER NOT NULL,
    event_type     TEXT    NOT NULL,
    schema_version INTEGER NOT NULL,
    timestamp      TEXT    NOT NULL,
    data           TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_events_question ON audit_events (question_id, sequence);
CREATE TRIGGER IF NOT EXISTS audit_events_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_events_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
-- A REPLACE conflict deletes the old row without firing the delete trigger, so an insert
-- may never reuse a sequence number that is already written.
CREATE TRIGGER IF NOT EXISTS audit_events_no_replace BEFORE INSERT ON audit_events
WHEN NEW.sequence IS NOT NULL AND EXISTS (SELECT 1 FROM audit_events WHERE sequence = NEW.sequence)
BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
"""

_COMMON = ("schema_version", "question_id", "attempt", "timestamp", "event_type")


def default_audit_path() -> Path:
    """``<data folder>/audit.sqlite``. Read on every call, so a changed env var takes effect."""
    configured = os.environ.get(DATA_DIR_ENV)
    folder = Path(configured) if configured else _REPO_ROOT / "data"
    return folder / AUDIT_DB_NAME


class AuditStore:
    """Append and read audit events. There is no update and no delete."""

    def __init__(self, path: Path | str | None = None):
        self._path = Path(path) if path is not None else default_audit_path()

    @property
    def path(self) -> Path:
        return self._path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self._path)
        try:
            connection.executescript(_SCHEMA)
            yield connection
        finally:
            connection.close()

    def append(self, event: Event) -> StoredEvent:
        """Write one event at the end of the log and return it with its sequence number."""
        event = _EVENT_ADAPTER.validate_python(event.model_dump())  # re-check before writing
        data = event.model_dump(mode="json", exclude=set(_COMMON))
        timestamp = event.timestamp
        with self._connect() as connection, connection:
            cursor = connection.execute(
                "INSERT INTO audit_events (question_id, attempt, event_type, schema_version, timestamp, data)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    event.question_id,
                    event.attempt,
                    event.event_type,
                    event.schema_version,
                    timestamp.astimezone(dt.timezone.utc).isoformat(),
                    json.dumps(data, sort_keys=True),
                ),
            )
            sequence = cursor.lastrowid
        return StoredEvent(sequence=sequence, event=event)

    def read(self, question_id: str, attempt: int | None = None) -> list[StoredEvent]:
        """Every event of one question (or of one of its attempts), in the order it was written."""
        if attempt is None:
            return self._select("WHERE question_id = ?", (question_id,))
        return self._select("WHERE question_id = ? AND attempt = ?", (question_id, attempt))

    def read_all(self) -> list[StoredEvent]:
        """Every event, in the order it was written."""
        return self._select("", ())

    def _select(self, where: str, params: tuple[Any, ...]) -> list[StoredEvent]:
        if not self._path.exists():
            return []
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT sequence, question_id, attempt, event_type, schema_version, timestamp, data"
                f" FROM audit_events {where} ORDER BY sequence",
                params,
            ).fetchall()
        return [_row_to_event(row) for row in rows]


def _row_to_event(row: tuple[Any, ...]) -> StoredEvent:
    sequence, question_id, attempt, event_type, schema_version, timestamp, data = row
    common = {
        "schema_version": schema_version,
        "question_id": question_id,
        "attempt": attempt,
        "timestamp": dt.datetime.fromisoformat(timestamp),
        "event_type": event_type,
    }
    payload = json.loads(data)
    # A row written by a newer schema version may carry fields this code does not know,
    # so it is kept as stored instead of being rejected.
    if event_type in KNOWN_EVENT_TYPES and schema_version <= EVENT_SCHEMA_VERSION:
        event = _EVENT_ADAPTER.validate_python({**payload, **common})
    else:
        event = UnknownEvent(**common, data=payload)
    return StoredEvent(sequence=sequence, event=event)
