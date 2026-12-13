"""Question history and reopen, read only from the audit log (TMP-30, Issue #39).

US-08, RC-09, RC-22; H10, H12; AR-7, AR-9; POLICY P-7, D-4, D-6. Every question asked on this
computer stays in the local ``audit.sqlite`` until the user deletes the file (D-4), so History
survives a restart. Each row and each reopened record is read from the recorded events (audit
events v8, ADR 0007): nothing is rerun, and no model is called (P-7). A reopened answer carries
the fingerprint of the dataset it was computed on, even after the dataset was changed (D-6).
"""

from __future__ import annotations

from typing import Any

from app.audit.events import AuditStore, StoredEvent

__all__ = ["RATING_LABELS", "STATUS_LABELS", "history_rows", "reopen"]

STATUS_LABELS = {"answered": "Answered", "empty": "No rows matched", "failed": "No answer",
                 "clarify": "Waiting for a choice"}
_LEVEL_LABELS = {"high": "High", "medium": "Medium", "low": "Low", "not_available": "Not available"}
#: How the user's rating is shown (POLICY P-7): stored as correct or incorrect.
RATING_LABELS = {"correct": "Marked correct", "incorrect": "Issue flagged", None: "Not rated"}  # prototype wording


def _group(stored: list[StoredEvent]) -> dict[str, list[StoredEvent]]:
    by_question: dict[str, list[StoredEvent]] = {}
    for item in sorted(stored, key=lambda s: s.sequence):
        by_question.setdefault(item.event.question_id, []).append(item)
    return by_question


def _last(events: list[Any], kind: str) -> Any:
    return next((e for e in reversed(events) if e.event_type == kind), None)


def _choice_text(events: list[Any]) -> str | None:
    """The meaning the user chose on the Clarify screen, in its templated words."""
    choice = _last(events, "clarification_choice")
    clarification = _last(events, "clarification")
    if choice is None or choice.choice is None or clarification is None:
        return None
    alternative = next((a for a in clarification.alternatives if a.get("id") == choice.choice), None)
    if alternative is None:
        return None
    return " · ".join(str(alternative[k]) for k in ("measure", "grouping", "time_period") if alternative.get(k))


def _row(question_id: str, items: list[StoredEvent]) -> dict[str, Any] | None:
    events = [s.event for s in items]
    asked = next((e for e in events if e.event_type == "question"), None)
    if asked is None:
        return None
    ended = _last(events, "outcome")
    state = ended.state if ended is not None else None
    answer = _last(events, "answer")
    trust = None
    if answer is not None:  # the support level of the attempt whose answer was released
        trust = next((e for e in reversed(events) if e.event_type == "trust_assessment"
                      and e.attempt == answer.attempt), None)
    elif state == "failed":
        trust = _last(events, "trust_assessment")
    feedback = _last(events, "feedback")
    rating = feedback.rating if feedback is not None else None
    return {
        "question_id": question_id,
        "question": asked.question,
        "asked_at": asked.timestamp.isoformat(),
        "state": state,
        "status": STATUS_LABELS.get(state or "", "Not finished"),
        "support": _LEVEL_LABELS[trust.level] if trust is not None else None,
        "clarified": _choice_text(events),
        "rating": rating,
        "rating_label": RATING_LABELS[rating],
        "dataset_fingerprint": asked.dataset_fingerprint,
    }


def history_rows(stored: list[StoredEvent]) -> list[dict[str, Any]]:
    """One row per recorded question, newest first. Fixed text and names only (H5)."""
    rows = [_row(qid, items) for qid, items in _group(stored).items()]
    return sorted((r for r in rows if r is not None), key=lambda r: r["asked_at"], reverse=True)


def reopen(stored: list[StoredEvent], max_attempts: int) -> dict[str, Any] | None:
    """One question as recorded: its History row, and its result in the shape the live status
    endpoint returns (``done`` with the answer, or ``failed``), so the same screens show it.

    Nothing is rerun and no model is called (P-7). A question that was left waiting for a choice
    has no result: ``status`` is ``None``.
    """
    grouped = _group(stored)
    if len(grouped) != 1:
        return None
    question_id, items = next(iter(grouped.items()))
    row = _row(question_id, items)
    if row is None:
        return None
    events = [s.event for s in items]
    answer = _last(events, "answer")
    ended = _last(events, "outcome")
    status: dict[str, Any] | None = None
    if answer is not None and row["state"] in ("answered", "empty"):
        status = {"question_id": question_id, "state": "done", "stage": "running", "answer": {
            "status": answer.status, "headline": answer.headline, "summary": answer.summary,
            "message": answer.message, "how_i_read": answer.how_i_read, "plan_steps": answer.plan_steps,
            "columns": answer.columns, "rows": answer.rows if answer.status == "answered" else [],
            "row_count": answer.row_count, "truncated": answer.truncated,
            "chosen_meaning": answer.chosen_meaning, "terms": answer.terms, "follow_ups": answer.follow_ups,
        }}
    elif ended is not None and ended.state == "failed":
        attempts = [{"attempt": e.attempt, "stage": e.stage, "reason": e.reason, "ran_query": e.ran_query}
                    for e in events if e.event_type == "attempt_outcome"]
        status = {"question_id": question_id, "state": "failed", "stage": ended.stage,
                  "attempt": ended.attempts or None, "max_attempts": max_attempts,
                  "attempts": attempts, "queries_run": ended.queries_run,
                  "failure": {"reason": ended.reason, "message": ended.message, "tried": ended.tried,
                              "rephrasing": ended.rephrasing}}
    return {"record": row, "status": status}


def recorded(question_id: str) -> list[StoredEvent]:
    """One question's stored audit events, read-only.

    The evaluation harness reads runs through this, since ``eval/`` may import ``pipeline`` but not
    ``audit`` (ARCHITECTURE §4).
    """
    return AuditStore().read(question_id)
