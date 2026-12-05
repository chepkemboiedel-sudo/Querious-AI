"""Question endpoints behind screens 5 and 6 (TMP-14; Issue #23; RC-09, RC-11, US-03, AR-12).

- ``POST /questions`` accepts a question, starts one run in the background and returns its
  ``question_id`` at once.
- ``GET /questions/{question_id}`` reports the current stage (understanding, planning,
  checking, running). The browser polls it about every 500 ms (OD-6). When the run has
  finished it also holds the answer (headline, summary, interpretation, table) or the
  failure reason and what was tried. It never holds SQL or the raw plan (RC-13), so the
  browser never receives SQL before it runs.
- ``GET /questions/{question_id}/events`` returns the run's audit events, read from the
  audit log (ARCHITECTURE Section 4: api reads audit only). It answers only after the run
  has finished, and events never hold row values. It is the demo view of the audit trail.

The API reaches the pipeline only through :func:`app.pipeline.question.run_question`.
Runs are kept in memory for polling; the audit log is the lasting record (H10, H12).
"""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from app.audit.events import AuditStore
from app.pipeline.question import Outcome, ProviderFactory, Stage, default_provider, run_question

router = APIRouter(prefix="/questions", tags=["questions"])

MAX_QUESTION_CHARS = 500

def get_provider_factory() -> ProviderFactory:
    """Gemini from the environment (OD-1). Tests override this with the mock provider (AR-11)."""
    return default_provider


class QuestionIn(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)


class _Run:
    def __init__(self) -> None:
        self.stage: Stage | None = None
        self.outcome: Outcome | None = None
        self.done = threading.Event()


_runs: dict[str, _Run] = {}
_lock = threading.Lock()
# Runs stay in memory for the life of the local, single-user process (H12); the audit log is
# the lasting record, so a restart losing them loses nothing that matters.
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="question")  # local, single-user


def _execute(question_id: str, question: str, factory: ProviderFactory, run: _Run) -> None:
    def on_stage(stage: Stage) -> None:
        run.stage = stage

    try:
        run.outcome = run_question(question_id, question, factory, audit=AuditStore(), on_stage=on_stage)
    finally:
        run.done.set()


@router.post("", status_code=202)
def ask(body: QuestionIn, factory: ProviderFactory = Depends(get_provider_factory)) -> dict:
    question = body.question.strip()
    if not question:
        raise HTTPException(422, detail={"reason": "empty", "message": "Type a question first."})
    question_id = uuid.uuid4().hex
    run = _Run()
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
    if not run.done.is_set():
        return {"question_id": question_id, "state": "working", "stage": run.stage or "understanding"}
    outcome = run.outcome
    if outcome is None:  # the run raised unexpectedly
        return {"question_id": question_id, "state": "failed", "stage": run.stage,
                "failure": {"reason": "internal", "message": "Something went wrong, so there is no answer.",
                            "tried": []}}
    if outcome.failure is not None:
        failure = asdict(outcome.failure)
        return {"question_id": question_id, "state": "failed", "stage": failure.pop("stage"),
                "failure": failure}
    answer: dict[str, Any] = asdict(outcome.answer)
    return jsonable_encoder({"question_id": question_id, "state": "done", "stage": "running",
                             "answer": answer})


@router.get("/{question_id}/events")
def events(question_id: str) -> dict:
    run = _get(question_id)
    if not run.done.is_set():
        raise HTTPException(409, detail={"reason": "running",
                                         "message": "The audit events are shown once the run has finished."})
    stored = AuditStore().read(question_id)
    return {"question_id": question_id,
            "events": [{"sequence": s.sequence, **s.event.model_dump(mode="json")} for s in stored]}
