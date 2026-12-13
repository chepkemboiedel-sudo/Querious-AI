"""History (screen 9; TMP-30, Issue #39): every question asked on this computer, read from the
local audit log. Read-only: nothing is rerun and no model is called (POLICY P-7). There is no route
that deletes history (POLICY D-4).

- ``GET /history`` lists one row per question, newest first: the question, when it was asked, its
  status, verification support, the meaning chosen on the Clarify screen and the user's rating.
- ``GET /history/{question_id}`` reopens one question: its row, and its recorded answer or failure
  in the same shape as ``GET /questions/{question_id}``. The evidence and the replay are read from
  the audit log by ``/questions/{question_id}/evidence`` and ``/replay``.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.encoders import jsonable_encoder

from app.audit.events import AuditStore
from app.pipeline.history import history_rows, reopen
from app.pipeline.question import MAX_ATTEMPTS

router = APIRouter(prefix="/history", tags=["history"])


@router.get("")
def history() -> dict:
    return jsonable_encoder({"questions": history_rows(AuditStore().read_all())})


@router.get("/{question_id}")
def reopen_question(question_id: str) -> dict:
    record = reopen(AuditStore().read(question_id), MAX_ATTEMPTS)
    if record is None:
        raise HTTPException(404, detail={"reason": "unknown_question",
                                         "message": "There is no question with that ID."})
    return jsonable_encoder(record)
