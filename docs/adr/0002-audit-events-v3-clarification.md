# ADR 0002: Audit event model version 3 (clarification)

- Status: Accepted by the owner on Issue #26 (comment of 2026-12-10, decisions 1 and 2). The PR waits for the owner's approval before merge.
- Date: 2026-12-10
- Rule or contract affected: the 🔒 audit event model (ARCHITECTURE.md §5, `backend/app/audit/events.py`). No hard rule changes.

## Context

Issue #26 (TMP-16) adds the ambiguity check. Its acceptance criteria require that "the user's selection is recorded in the audit log and revalidated before planning" (RC-20), and H10 requires every step to be audited. Version 2 (ADR 0001) has no event that can hold the alternatives offered or the user's choice. Writing them into an existing type (for example `check_result.detail`) would work around the contract, so the format needs a documented decision.

## Decision

Extend the model to `schema_version` 3, again only with new event types (the ADR 0001 additive rule):

- new `clarification` (attempt 0): `ambiguous` (true only when the user is asked to choose), `model_flagged` (the model's own answer, kept as given; it can be true when fewer than two valid meanings remained, so `ambiguous` is false), `alternatives` (the schema-valid meanings shown, each with its `id`, its structured `interpretation` in IR parts, and its templated `measure`, `grouping` and `time_period` text), `rejected` (each dropped alternative's index and validation issues: field, code and problem, never row values), `model` and `prompt_version`;
- new `clarification_choice` (attempt 0): `choice` (the chosen `id`, or `null` for "None of these, rephrase"), `interpretation` (the chosen meaning), `valid` (the revalidation result, `null` with no choice) and `issues`.

The table, the append-only triggers and the read rules stay the same. Rows written by versions 1 and 2 read back unchanged.

## Consequences

- The Clarify screen (TMP-17), history (TMP-30) and replay (TMP-29) can read the choices offered and the choice made from the log instead of reconstructing them (H10).
- Clarification precision and recall in the evaluation (US-13) can be measured from `clarification` events: `model_flagged` for what the model said, `ambiguous` for whether the user was asked.
- TMP-28 still adds the remaining RC-09 fields as a later version, under the same additive rule.
- Any later change that removes or renames a field, or changes its meaning, still needs a new ADR.
