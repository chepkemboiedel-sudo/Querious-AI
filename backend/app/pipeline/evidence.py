"""The evidence behind an answer, read from the audit log (TMP-27, Issue #6; US-05, RC-13, RC-17, RC-19).

:func:`build_evidence` turns the stored audit events of one question into what screen 7 shows:

- **verification**: the recorded ``trust_assessment`` (level, its reasons, and the note that
  verification support is not a probability that the answer is correct). Never recomputed here,
  and never a percentage (H11, AR-8).
- **data_used**: the recorded ``provenance``: sources, columns, rows considered, rows per
  source, returned rows, truncation, the filters in plain words, and the dataset fingerprint.
- **how**: for "How I got this": the recorded risk class and its reasons, the checks grouped by
  the risk class that adds them, the executed SQL exactly as recorded, and the policy versions.

Everything comes from one attempt's events, through fixed templates (H9, H10, AR-7). Nothing
calls a model, runs a query or reconstructs a value. A missing event leaves its part out
(``None``): the cards show recorded evidence only, never placeholders.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.pipeline import risk

__all__ = ["CHECK_LABELS", "GROUP_TITLES", "build_evidence"]

_LEVEL_LABELS = {"high": "High", "medium": "Medium", "low": "Low", "not_available": "Not available"}

#: Plain names for the registry checks (POLICY terminology). No percentage signs (US-05).
CHECK_LABELS = {
    "schema_validation": "The plan matches the schema and the business definitions",
    "read_only_safety": "The query is a single read-only SELECT",
    "execution_limits": "The query ran within the time and row limits",
    "empty_result": "The result is not empty",
    "impossible_percentage": "No percentage is below 0 or above 100",
    "row_multiplication": "The join did not multiply rows",
    "aggregate_type": "Each calculation fits its column's type",
    "null_handling": "Blank values were handled",
    "grouping_grain": "The grouping matches the question",
    "date_boundary": "The date range matches the question",
    "join_cardinality": "The join matches its declared relationship",
    "reconciliation": "The groups add up to an independent recount",
    "chosen_meaning": "The plan matches the meaning you chose",
}
_OUTCOME_LABELS = {"passed": "Passed", "warning": "Warning", "failed": "Failed", "unavailable": "Unavailable",
                   "not_run": "Not run"}

#: The risk groups of "How I got this", in order, from the registry's classes (RC-18).
GROUP_TITLES = (("all", "Required for every query"), ("medium", "Added for Medium and High risk"),
                ("high", "Added for High risk"), ("other", "Other recorded checks"))

_OPS = {"=": "is", "!=": "is not", "<": "is less than", "<=": "is at most", ">": "is more than",
        ">=": "is at least", "in": "is one of"}


def _group(check: str) -> str:
    for entry in risk.REGISTRY:
        if entry.check == check:
            if "low" in entry.classes:
                return "all"
            return "medium" if "medium" in entry.classes else "high"
    return "other"  # not in the registry: never shown as required for every query


def _literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return f"'{value}'"
    if isinstance(value, list):
        return ", ".join(_literal(v) for v in value)
    return str(value)


def _column(ref: Any) -> str:
    if isinstance(ref, dict):
        return f"{ref.get('table')}.{ref.get('column')}"
    return str(ref)


def _filter_text(predicate: dict[str, Any]) -> str:
    """One recorded predicate in plain words, with what it applies to (RC-19, #35)."""
    col = _column(predicate.get("column"))
    kind = predicate.get("kind")
    if kind == "in":
        text = f"{col} is one of {_literal(predicate.get('values') or [])}"
    elif predicate.get("op") == "in":
        text = f"{col} is one of {_literal(predicate.get('value') or [])}"
    elif kind == "between":
        text = f"{col} is between {_literal(predicate.get('low'))} and {_literal(predicate.get('high'))}"
    elif kind == "relative_date":
        last, unit = predicate.get("last"), predicate.get("unit")
        text = f"{col} is in the last {last} {unit if last == 1 else f'{unit}s'}"
        resolved = predicate.get("resolved")
        if isinstance(resolved, dict):
            text += f", from {resolved.get('start')} to {resolved.get('end')}"
    elif predicate.get("op") == "within_last_days":
        text = f"{col} is within the last {predicate.get('value')} days"
    else:
        text = f"{col} {_OPS.get(predicate.get('op'), predicate.get('op'))} {_literal(predicate.get('value'))}"
    applies_to = predicate.get("applies_to")
    if applies_to and applies_to != "rows considered":
        text += f" (applies to {applies_to})"
    return text


def _verification(trust: Any) -> dict[str, Any]:
    reasons = list(trust.reasons)
    # The policy's reasons start with "Verification support: <level>." and end with the note.
    note = reasons[-1] if reasons and reasons[-1].startswith("Verification support is not") else None
    body = reasons[1:-1] if note is not None else reasons[1:]
    return {"level": trust.level, "label": _LEVEL_LABELS[trust.level], "reasons": body, "note": note,
            "blocked_by": list(trust.blocked_by), "policy_version": trust.policy_version}


def _data_used(prov: Any) -> dict[str, Any]:
    tables = [s.get("table") for s in prov.sources if s.get("table")]
    datasets = sorted({s.get("dataset") for s in prov.sources if s.get("dataset")})
    return {
        "dataset": datasets[0] if len(datasets) == 1 else None,
        "sources": tables,
        "columns": list(prov.columns),
        "rows_considered": prov.rows_considered,
        "per_source": list(prov.contributing_rows) if prov.contributing_rows is not None else None,
        "returned_rows": prov.returned_rows,
        "truncated": prov.truncated,
        "filters": [_filter_text(p) for p in prov.predicates],
        "fingerprint": prov.dataset_fingerprint,
        "complete": prov.complete,
    }


def _how(risk_event: Any, trust: Any, compiled: Any) -> dict[str, Any]:
    checks = (trust.signals.get("checks") if trust is not None else None) or []
    groups = []
    for key, title in GROUP_TITLES:
        items = [{"check": c["check"], "name": CHECK_LABELS.get(c["check"], c["check"].replace("_", " ")),
                  "outcome": c["outcome"], "outcome_label": _OUTCOME_LABELS.get(c["outcome"], c["outcome"]),
                  "mandatory": bool(c.get("mandatory")), "detail": c.get("detail")}
                 for c in checks if _group(c["check"]) == key]
        if items:
            groups.append({"group": key, "title": title, "checks": items})
    return {
        "risk_class": risk_event.risk_class if risk_event is not None else None,
        "risk_label": risk_event.risk_class.capitalize() if risk_event is not None else None,
        "risk_reasons": [r.get("reason") for r in risk_event.rules] if risk_event is not None else [],
        "check_groups": groups,
        "sql": compiled.sql if compiled is not None else None,
        "policies": {
            "risk_policy": getattr(risk_event, "policy_version", None),
            "check_registry": getattr(risk_event, "registry_version", None),
            "trust_policy": getattr(trust, "policy_version", None),
        },
    }


def build_evidence(stored: Sequence[Any]) -> dict[str, Any] | None:
    """Screen 7's evidence from one question's stored audit events, or ``None`` if none is recorded.

    The attempt shown is the last one with a ``trust_assessment``: the released answer's, or the
    attempt whose verification support was Not available. Pure: same events, same result.
    """
    events = [s.event for s in stored]
    trusts = [e for e in events if getattr(e, "event_type", None) == "trust_assessment"]
    if not trusts:
        return None
    trust = trusts[-1]
    attempt = trust.attempt

    def last(event_type: str) -> Any:
        found = [e for e in events if getattr(e, "event_type", None) == event_type and e.attempt == attempt]
        return found[-1] if found else None

    prov, compiled, risk_event = last("provenance"), last("compiled_query"), last("risk_classification")
    sequence = next((s.sequence for s in stored if s.event is trust), None)
    return {
        "attempt": attempt,
        "record": {"question_id": trust.question_id, "attempt": attempt, "sequence": sequence,
                   "recorded_at": trust.timestamp.isoformat()},
        "verification": _verification(trust),
        "data_used": _data_used(prov) if prov is not None else None,
        "how": _how(risk_event, trust, compiled),
    }
