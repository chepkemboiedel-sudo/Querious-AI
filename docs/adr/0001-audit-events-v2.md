# ADR 0001: Audit event model version 2

- Status: Accepted by the owner on Issue #23 (Q1, option A). The PR waits for the owner's approval before merge.
- Date: 2026-12-05
- Rule or contract affected: the 🔒 audit event model (ARCHITECTURE.md §5, `backend/app/audit/events.py`). No hard rule changes.

## Context

Issue #23 (TMP-14) needs audit events that hold the plan, the SQL, errors, the model identifier and the dataset fingerprint (RC-09). Version 1 (#17) has only `question`, `plan_attempt` (the plan), `error` and `check_result`, and leaves the other RC-09 fields to TMP-28. ARCHITECTURE §5 and implementation plan §1 require a documented human decision before the audit format changes.

## Decision

Extend the model to `schema_version` 2, using only new event types and new fields that have defaults:

- `question.dataset_fingerprint` (default `null`);
- `plan_attempt.model` and `plan_attempt.prompt_version` (default `null`);
- new `compiled_query`: `sql`, the validated `plan` with relative dates resolved, `today`, `resolved_dates` and `semantic_version`;
- new `execution`: `columns`, `row_count`, `truncated`, `elapsed_ms`. It has no field for row values (H4, POLICY D-1).

The table, the append-only triggers and the read rules stay the same. A row written by a newer version, or of an unknown type, is still read back as `UnknownEvent`.

## Consequences

- Version-1 rows read back unchanged, with the new fields at their defaults (tested in `test_audit_events.py`).
- The question API (#23) and its read-only `GET /questions/{question_id}/events` route use these events. Provenance and replay can read the SQL and the model from the log instead of reconstructing them (H10).
- TMP-28 still adds the remaining RC-09 fields (policy versions, signals, provenance) as a later version, under the same additive rule.
- Any later change that removes or renames a field, or changes its meaning, still needs a new ADR.
