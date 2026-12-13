"""Question endpoints behind screens 4, 5 and 6 (TMP-14, TMP-16; Issues #23, #26).

RC-09, RC-11, RC-20, US-03, US-04; H7; AR-12.

- ``POST /questions`` accepts a question, starts one run in the background and returns its
  ``question_id`` at once.
- ``GET /questions/{question_id}`` reports the current stage (understanding, planning,
  checking, running), and from planning on the current ``attempt`` with ``max_attempts`` (3),
  for "Attempt n of 3" (TMP-19, Issue #10). The browser polls it about every 500 ms (OD-6).
  Once the plan is checked and before the answer query runs, it also carries the ``preview``
  (#36): operations, risk class, a short reason and the extra checks; a corrected plan replaces it.
  A failed run also reports each attempt's outcome (``attempts``: attempt, stage, reason,
  ``ran_query``) and ``queries_run``, for the failure screen (Issue #30). When the run has
  finished it also holds the answer (headline, summary, interpretation, table) or the
  failure reason and what was tried. It never holds SQL or the raw plan (RC-13), so the
  browser never receives SQL before it runs.
- When the question has more than one meaning (TMP-16), the run stops before anything is
  planned or run, and ``GET /questions/{question_id}`` reports ``state: "clarify"`` with two
  or three ``alternatives``. Each has an ``id`` and its templated ``measure``, ``grouping``
  and ``time_period`` text. Nothing is preselected.
- ``POST /questions/{question_id}/selection`` takes the user's choice: ``{"alternative_id":
  <id>}``, or ``{"alternative_id": null}`` for "None of these, rephrase", which runs nothing.
  The choice is revalidated and recorded before planning; then the run goes on and is polled
  as before. It is accepted once, and only while the question is waiting for it.
- ``GET /questions/{question_id}/events`` returns the run's audit events, read from the
  audit log (ARCHITECTURE Section 4: api reads audit only). It answers only after the run
  has finished, and events never hold row values. It is the demo view of the audit trail.
- ``POST /questions/{question_id}/feedback`` stores the user's rating of a released answer
  (#40, POLICY P-7) as a new ``feedback`` audit event: ``correct`` or ``incorrect``.
- ``GET /questions/{question_id}/replay`` returns the correction replay (#38), read only from the
  audit log: each attempt's stage, outcome label, error, plan change and, only when its query
  reached the database, its SQL. No model call and no query; it works after a restart too.
- ``GET /questions/{question_id}/evidence`` returns screen 7's evidence, built from the audit
  log by fixed templates (TMP-27, Issue #6; H10, AR-7): the recorded verification support with
  its reasons, the Data used provenance, and for "How I got this" the risk class, the checks
  grouped by risk, and the executed SQL exactly as recorded. It answers only after the run has
  finished, and ``evidence`` is ``null`` when no verification support was recorded (for example
  a run that stopped before a query ran). SQL reaches the browser only here and from ``/replay``,
  after it ran, and the browser shows it only inside "How I got this" and "Replay correction"
  (RC-13, RC-22, POLICY P-3).

The API runs the pipeline only through :func:`app.pipeline.question.run_question` (and
:func:`~app.pipeline.question.continue_question`), and builds screen 7's evidence from the audit
log with :func:`app.pipeline.evidence.build_evidence`, which runs nothing.
Runs are kept in memory for polling; the audit log is the lasting record (H10, H12).
"""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from app.audit.events import AuditStore, FeedbackEvent
from app.pipeline.evidence import build_evidence
from app.pipeline.preview import Preview
from app.pipeline.replay import build_replay
from app.pipeline.question import (
    MAX_ATTEMPTS,
    Clarification,
    Outcome,
    ProviderFactory,
    Stage,
    continue_question,
    default_provider,
    run_question,
)

router = APIRouter(prefix="/questions", tags=["questions"])

MAX_QUESTION_CHARS = 500

def get_provider_factory() -> ProviderFactory:
    """Gemini from the environment (OD-1). Tests override this with the mock provider (AR-11)."""
    return default_provider


class QuestionIn(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)


class FeedbackIn(BaseModel):
    """The user's rating (POLICY P-7): "Correct" is stored as ``correct``, "Flag an issue" as
    ``incorrect``. No free text (#40 non-goal)."""

    model_config = {"extra": "forbid"}
    rating: Literal["correct", "incorrect"]


class SelectionIn(BaseModel):
    """The chosen alternative's ``id``, or ``null`` for "None of these, rephrase"."""

    alternative_id: int | None


class _Run:
    def __init__(self, question: str, factory: ProviderFactory) -> None:
        self.question = question
        self.factory = factory
        self.stage: Stage | None = None
        self.attempt: int | None = None  # the current planning attempt, from planning on
        self.preview: dict[str, Any] | None = None  # the checked plan's preview (#36), before it runs
        self.outcome: Outcome | None = None
        self.done = threading.Event()

    @property
    def awaiting_choice(self) -> bool:
        return self.done.is_set() and self.outcome is not None and self.outcome.clarification is not None


_runs: dict[str, _Run] = {}
_lock = threading.Lock()
# Runs stay in memory for the life of the local, single-user process (H12); the audit log is
# the lasting record, so a restart losing them loses nothing that matters.
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="question")  # local, single-user


def _set_stage(run: _Run):
    def on_stage(stage: Stage) -> None:
        run.stage = stage
    return on_stage


def _set_attempt(run: _Run):
    def on_attempt(attempt: int) -> None:
        run.attempt = attempt
        run.preview = None  # a new attempt's plan is not checked yet
    return on_attempt


def _set_preview(run: _Run):
    def on_preview(preview: Preview) -> None:
        run.preview = preview.for_api()
    return on_preview


def _execute(question_id: str, question: str, factory: ProviderFactory, run: _Run) -> None:
    try:
        run.outcome = run_question(question_id, question, factory, audit=AuditStore(),
                                   on_stage=_set_stage(run), on_attempt=_set_attempt(run),
                                   on_preview=_set_preview(run))
    finally:
        run.done.set()


def _continue(question_id: str, run: _Run, clarification: Clarification, choice: int | None) -> None:
    try:
        run.outcome = continue_question(question_id, run.question, clarification, choice, run.factory,
                                        audit=AuditStore(), on_stage=_set_stage(run),
                                        on_attempt=_set_attempt(run), on_preview=_set_preview(run))
    finally:
        run.done.set()


@router.post("", status_code=202)
def ask(body: QuestionIn, factory: ProviderFactory = Depends(get_provider_factory)) -> dict:
    question = body.question.strip()
    if not question:
        raise HTTPException(422, detail={"reason": "empty", "message": "Type a question first."})
    question_id = uuid.uuid4().hex
    run = _Run(question, factory)
    with _lock:
        _runs[question_id] = run
    _worker.submit(_execute, question_id, question, factory, run)
    return {"question_id": question_id}


def _get(question_id: str) -> _Run:
    with _lock:
        run = _runs.get(question_id)
    if run is None:
        raise HTTPException(404, detail={"reason": "unknown_question",
                                         "message": "There is no question with that ID."})
    return run


@router.get("/{question_id}")
def status(question_id: str) -> dict:
    run = _get(question_id)
    # Read the run under the lock that select() holds while it resets it, so a poll never sees
    # a finished run whose outcome was just cleared for the next step.
    with _lock:
        done, outcome, stage, attempt, preview = (run.done.is_set(), run.outcome, run.stage, run.attempt,
                                                  run.preview)
    if not done:
        # ``preview`` (#36): the checked plan's operations, risk class, reason and extra checks, from
        # the checking stage on; ``null`` before that. No SQL, no values, no promise of accuracy.
        return {"question_id": question_id, "state": "working", "stage": stage or "understanding",
                "attempt": attempt, "max_attempts": MAX_ATTEMPTS, "preview": preview}
    if outcome is None:  # the run raised unexpectedly
        return {"question_id": question_id, "state": "failed", "stage": stage,
                "failure": {"reason": "internal", "message": "Something went wrong, so there is no answer.",
                            "tried": []}}
    if outcome.clarification is not None:
        # Nothing has run yet (H7, RC-20). Descriptions are templated (H9); no plan, no SQL.
        return {"question_id": question_id, "state": "clarify", "stage": "understanding",
                "alternatives": [{"id": a.id, "measure": a.text.measure, "grouping": a.text.grouping,
                                  "time_period": a.text.time_period}
                                 for a in outcome.clarification.alternatives]}
    if outcome.failure is not None:
        failure = asdict(outcome.failure)
        # Attempt numbers and counts sit beside the failure, never in it: the failure holds no
        # number (H5). They describe the run (screen 8's attempt list), not the data.
        attempts = failure.pop("attempts")
        return {"question_id": question_id, "state": "failed", "stage": failure.pop("stage"),
                "attempt": attempts or None, "max_attempts": MAX_ATTEMPTS,
                "attempts": [asdict(record) for record in outcome.attempt_log],
                "queries_run": outcome.queries_run, "failure": failure}
    answer: dict[str, Any] = asdict(outcome.answer)
    return jsonable_encoder({"question_id": question_id, "state": "done", "stage": "running",
                             "answer": answer})


@router.post("/{question_id}/selection", status_code=202)
def select(question_id: str, body: SelectionIn) -> dict:
    run = _get(question_id)
    with _lock:
        if not run.awaiting_choice:
            raise HTTPException(409, detail={"reason": "not_waiting",
                                             "message": "This question is not waiting for a choice."})
        clarification = run.outcome.clarification
        choice = body.alternative_id
        if choice is not None and clarification.find(choice) is None:
            raise HTTPException(422, detail={"reason": "unknown_choice",
                                             "message": "That choice was not one of the meanings offered."})
        # Accept the choice once: from here the run is working again. Clear "done" before the
        # outcome, under the lock status() reads with, so no poll sees a false failure.
        run.done.clear()
        run.outcome, run.stage, run.attempt, run.preview = None, "understanding", None, None
    _worker.submit(_continue, question_id, run, clarification, choice)
    return {"question_id": question_id}


@router.get("/{question_id}/events")
def events(question_id: str) -> dict:
    run = _get(question_id)
    if not run.done.is_set():
        raise HTTPException(409, detail={"reason": "running",
                                         "message": "The audit events are shown once the run has finished."})
    stored = AuditStore().read(question_id)
    return {"question_id": question_id,
            "events": [{"sequence": s.sequence, **s.event.model_dump(mode="json")} for s in stored]}


@router.get("/{question_id}/evidence")
def evidence(question_id: str) -> dict:
    with _lock:
        run = _runs.get(question_id)
    if run is not None:
        with _lock:
            done, outcome = run.done.is_set(), run.outcome
        if not done or outcome is None or outcome.clarification is not None:
            raise HTTPException(409, detail={"reason": "running",
                                             "message": "The evidence is shown once the run has finished."})
    elif not AuditStore().read(question_id):
        # Not in memory (asked before a restart, #39): read from the audit log, or 404 if unknown.
        raise HTTPException(404, detail={"reason": "unknown_question",
                                         "message": "There is no question with that ID."})
    return jsonable_encoder({"question_id": question_id, "evidence": build_evidence(AuditStore().read(question_id))})


@router.get("/{question_id}/replay")
def replay(question_id: str) -> dict:
    """The correction replay (#38): each attempt as recorded in the audit log, never a new run.

    It reads only the audit log, so it also works for a question asked before a restart. 409 while
    the question is still running; 404 when nothing was recorded for it.
    """
    with _lock:
        run = _runs.get(question_id)
    if run is not None and not run.done.is_set():
        raise HTTPException(409, detail={"reason": "running",
                                         "message": "The replay is shown once the run has finished."})
    stored = AuditStore().read(question_id)
    if not stored:
        raise HTTPException(404, detail={"reason": "unknown_question",
                                         "message": "There is no question with that ID."})
    return {"question_id": question_id, "replay": build_replay(stored)}


@router.post("/{question_id}/feedback")
def feedback(question_id: str, body: FeedbackIn) -> dict:
    """Rate a released answer (screen 10; TMP-31, Issue #40; US-09, POLICY P-7).

    The rating is a new ``feedback`` event in the append-only audit log, linked to the question:
    earlier events are never changed, and the latest rating counts. It changes nothing else: not
    the answer, its evidence or its verification support. Nothing is rerun and no AI is called.
    It works for a question reopened from History after a restart. 404 for an unknown question;
    409 when the question has no released answer to rate.
    """
    with _lock:
        run = _runs.get(question_id)
    if run is not None and not run.done.is_set():
        raise HTTPException(409, detail={"reason": "not_answered",
                                         "message": "Only a released answer can be rated."})
    store = AuditStore()
    stored = store.read(question_id)
    if not stored:
        raise HTTPException(404, detail={"reason": "unknown_question",
                                         "message": "There is no question with that ID."})
    outcomes = [s.event for s in stored if s.event.event_type == "outcome"]
    if not outcomes or outcomes[-1].state not in ("answered", "empty"):
        raise HTTPException(409, detail={"reason": "not_answered",
                                         "message": "Only a released answer can be rated."})
    # Linked to the question and to the attempt whose answer was released (RC-09).
    answer = next(s.event for s in reversed(stored) if s.event.event_type == "answer")
    store.append(FeedbackEvent(question_id=question_id, attempt=answer.attempt, rating=body.rating))
    return {"question_id": question_id, "rating": body.rating}

