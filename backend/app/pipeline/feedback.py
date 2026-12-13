"""Answer feedback: the user's rating of a released answer (TMP-31, Issue #40; US-09, POLICY P-7).

The rating is written through the pipeline, as every audit write is (ARCHITECTURE §4: ``api``
reads ``audit`` only). It is a new ``feedback`` event (audit events v8, ADR 0007), linked to the
question and to the attempt whose answer was released. Earlier events are never changed, and the
latest rating counts. It changes nothing else: not the answer, its evidence or its verification
support. Nothing is rerun and no model is called.
"""

from __future__ import annotations

from typing import Literal

from app.audit.events import AuditStore, FeedbackEvent

__all__ = ["FeedbackRefused", "record_feedback"]

Rating = Literal["correct", "incorrect"]


class FeedbackRefused(Exception):
    """The question cannot be rated: ``unknown_question`` or ``not_answered``."""

    def __init__(self, reason: Literal["unknown_question", "not_answered"]):
        self.reason = reason
        super().__init__(reason)


def record_feedback(question_id: str, rating: Rating, audit: AuditStore | None = None) -> Rating:
    """Append the rating for ``question_id``. Raises :class:`FeedbackRefused` if it cannot be rated."""
    store = audit or AuditStore()
    stored = store.read(question_id)
    if not stored:
        raise FeedbackRefused("unknown_question")
    events = [s.event for s in stored]
    outcome = next((e for e in reversed(events) if e.event_type == "outcome"), None)
    answer = next((e for e in reversed(events) if e.event_type == "answer"), None)
    if outcome is None or outcome.state not in ("answered", "empty") or answer is None:
        raise FeedbackRefused("not_answered")
    store.append(FeedbackEvent(question_id=question_id, attempt=answer.attempt, rating=rating))
    return rating
