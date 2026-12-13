"""The correction replay, read from the audit log (TMP-29, Issue #38).

US-06, RC-22; H5, H6, H10; AR-7. The replay is a view of what was recorded, never a new run: it
reads one question's immutable audit events (audit events v8, ADR 0007) and lays out each attempt:
its number, the stage where it stopped, the error, how its plan changed from the attempt before,
and how it ended ("Not executed", "Executed but failed checks" or "Answer released", RC-22). It
calls no model and runs no query, so reopening it later gives the same replay. SQL is shown only
for an attempt whose query actually reached the database. No result row is ever shown: a failed
attempt's result is not an answer, and the released answer is shown on its own screen. An error
raised after the query ran (a database error or failed check) has its quoted values and numbers
removed, as for the model (H4), so a failed attempt shows no value or number from the data (H5).
Planning and validation errors name only parts of the plan, and are shown as recorded.
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.audit.events import StoredEvent
from app.pipeline.planner import strip_literals
from app.pipeline.question import REASONS

__all__ = ["LABELS", "build_replay"]

#: The three RC-22 labels, as shown.
LABELS = {"not_executed": "Not executed", "executed_failed_checks": "Executed but failed checks",
          "answer_released": "Answer released"}
_STAGES = {"understanding": "Understanding", "planning": "Planning", "checking": "Validation",
           "running": "Execution and checks"}
_RELEASED = "The plan passed validation, was compiled, ran read-only and passed its required checks."
NOTE = "Replay reads recorded audit events; it does not call the AI or rerun the query."


def _ref(value: Any) -> Any:
    """``{"table": "orders", "column": "amount"}`` as ``orders.amount``; other values as they are."""
    if isinstance(value, dict) and set(value) == {"table", "column"}:
        return f"{value['table']}.{value['column']}"
    if isinstance(value, dict):
        return {k: _ref(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_ref(v) for v in value]
    return value


def _text(value: Any) -> str:
    if value in (None, [], {}):
        return "none"
    if isinstance(value, str):
        return value
    return json.dumps(_ref(value), ensure_ascii=False, separators=(", ", ": "))


def _plan_change(before: dict[str, Any] | None, after: dict[str, Any] | None) -> list[str]:
    """How the plan changed from the previous attempt, part by part. Plan parts only, no data."""
    if after is None:
        return ["No valid plan was drafted."]
    if before is None:
        return ["A new plan was drafted."]
    changes = []
    for key in sorted(set(before) | set(after)):
        if key == "ir_version" or before.get(key) == after.get(key):
            continue
        changes.append(f"{key.replace('_', ' ')}: {_text(before.get(key))} → {_text(after.get(key))}")
    return changes or ["The plan did not change."]


_NOTHING_RAN = re.compile(r", so nothing was run(?: on your data)?\.")


def _attempt_reason(reason: str) -> str:
    """The fixed reason for one attempt. "Nothing was run" is about this attempt, not the whole
    question, since an earlier attempt may have run a query (#30)."""
    text = REASONS.get(reason, "The attempt stopped.")
    return _NOTHING_RAN.sub(", so this attempt ran no query.", text)


def _error_text(error: Any) -> str:
    """The recorded error. Quoted text and numbers are removed once a query has run (H5), and from a
    planning error, which can echo text the model wrote (H1)."""
    return strip_literals(error.message) if error.stage in ("running", "planning") else error.message


def build_replay(stored: list[StoredEvent]) -> dict[str, Any]:
    """The replay of one question from its recorded events. Read-only and deterministic."""
    events = [s.event for s in sorted(stored, key=lambda s: s.sequence)]
    by_attempt: dict[int, list[Any]] = {}
    for event in events:
        if event.attempt:
            by_attempt.setdefault(event.attempt, []).append(event)

    steps, previous_plan = [], None
    for attempt in sorted(by_attempt):
        mine = by_attempt[attempt]
        ended = next((e for e in reversed(mine) if e.event_type == "attempt_outcome"), None)
        if ended is None:
            continue  # an attempt written before audit events v8 has no recorded outcome
        plans = [e for e in mine if e.event_type == "plan_attempt"]
        plan = plans[-1].plan if plans else None
        # The attempt's own errors: those recorded before its outcome. A run-level error (such as the
        # missing-data classification) can be written under the last attempt after it ended.
        errors = [e for e in mine[:mine.index(ended)] if e.event_type == "error"]
        compiled = next((e for e in mine if e.event_type == "compiled_query"), None)
        failed = [e.check for e in mine if e.event_type == "check_result" and e.outcome == "failed"]
        released = ended.label == "answer_released"
        steps.append({
            "attempt": attempt,
            "stage": ended.stage,
            "stage_label": _STAGES.get(ended.stage, ended.stage),
            "label": ended.label,
            "outcome": LABELS[ended.label],
            "reason": _RELEASED if released else _attempt_reason(ended.reason),
            "error": _error_text(errors[-1]) if errors and not released else None,
            "failed_checks": failed,
            "plan_change": _plan_change(previous_plan, plan) if attempt > 1 else [],
            # SQL only when the query actually reached the database (RC-22).
            "sql": compiled.sql if compiled is not None and ended.ran_query else None,
        })
        previous_plan = plan if plan is not None else previous_plan

    final = next((e for e in reversed(events) if e.event_type == "outcome"), None)
    outcome = None
    if final is not None:
        outcome = {"state": final.state,
                   "text": ("Answer released" if final.state in ("answered", "empty")
                            else "Waiting for a choice" if final.state == "clarify"
                            # the message as recorded, which says whether a query ran (#30)
                            else final.message or REASONS.get(final.reason or "", "No answer was released."))}
    return {"attempts": steps, "total": len(steps), "outcome": outcome, "note": NOTE}
