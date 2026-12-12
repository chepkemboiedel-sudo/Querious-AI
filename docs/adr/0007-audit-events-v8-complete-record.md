# ADR 0007: Audit event model version 8 (the complete RC-09 record)

- Status: Proposed for Issue #37. The owner's decisions, given in chat on 2026-12-12:
  - #37 defines the feedback event, so History (#39) can show "not rated" and Answer feedback (#40) only writes it;
  - the choices marked **(owner)** below: store the result rows (yes), label a database error `executed_failed_checks` (yes), read "schema version" as the IR plus semantic-layer format versions (yes), and record the follow-ups with the answer (option A).

  The owner's GitHub approval of this PR accepts the ADR. It ships in the same PR as the code, as ADRs 0001–0006 did.
- Date: 2026-12-12
- Rule or contract affected: the 🔒 audit event model (ARCHITECTURE.md §5, `backend/app/audit/events.py`). The statement in ADR 0001 that no event holds row values is narrowed: the new `answer` event holds the released result. No hard rule changes: H4 and POLICY D-1 govern what goes to the model, and the answer event never does.

## Context

Issue #37 (TMP-28) asks for one complete, reproducible record per question (RC-09). Version 7 already holds the question, the clarification and the choice, each plan with the model identifier and prompt version, the risk class and policy versions, the SQL, execution metadata, errors, check outcomes, provenance and verification support with its signals. Missing are:

- the semantic-layer and plan-schema versions for the question as a whole (the semantic version was only recorded when a plan compiled);
- the capability result (the validator and capability gate's outcome) when a plan passes;
- per-attempt outcomes for the correction replay (RC-22: "not executed", "executed but failed checks", "answer released");
- the result summary. History (#39, US-08) must reopen "the original answer" with zero executions (POLICY P-7), so the answer must be stored as shown;
- the final outcome of the question, for the History row's status;
- feedback (US-09).

## Decision

Extend the model to `schema_version` 8, under the additive rule of ADR 0001:

- `question` gains `semantic_version`, `semantic_format_version` and `ir_version` (default `null`). The semantic layer is now read before the question event is written; a semantic-layer error is still recorded and still ends the run.
- New `capability` (one per attempt whose plan reached the validator): `supported`, and `issues` (`field`, `code`, `item`, `problem`) when it was refused.
- New `attempt_outcome` (one per attempt): `stage`, `reason`, `ran_query` and `label`. **(owner)** A database error or timeout is labelled `executed_failed_checks`, because the query reached the database; the replay shows the database error as the failed check. An attempt stopped before its query reached the data is `not_executed`.
- New `answer` (one per released answer): the templated `headline`, `summary`, `message`, `how_i_read`, `plan_steps`, `terms` and `chosen_meaning`; **(owner)** the up to three `follow_ups` shown with it (`question`, `basis`; names only, #41), so a reopened answer shows the same follow-ups without rebuilding them; and the result's `columns`, `rows`, `row_count` and `truncated`. **(owner)** The rows are stored (up to the 5,000-row limit), as JSON values the way the API sends them, so reopening shows the original table without rerunning. This is the only event with result values. It stays in the local `audit.sqlite` (H12, POLICY D-4) and never goes to the model (H4, D-1). The alternative, storing only the text, would make a reopened answer show a headline with no table.
- New `outcome` (question-level, attempt 0): `state` (`answered`, `empty`, `clarify`, `failed`), and for a failure its `reason`, `stage`, fixed `message`, `rephrasing`, `tried`, `attempts` and `queries_run`. A clarified question has one `clarify` outcome and one after the choice; the latest counts.
- New `feedback` (question-level): `rating`, `correct` or `incorrect` (POLICY P-7). A new rating is a new event; the latest counts. #37 only defines it; #40 writes it.

**(owner)** "Schema version" in RC-09 is read as the plan (IR) schema version plus the semantic-layer format version; the dataset's own schema is identified by the dataset fingerprint already recorded. The table, the append-only triggers and the read rules stay the same. Rows from versions 1 to 7 read back with the new fields at their defaults.

## Consequences

- History, the correction replay and feedback (#38, #39, #40) are views of these events, with no rerun and no model call (H10, AR-7).
- `GET /questions/{id}/events` now includes the `answer` event, so it can return result values. It is local and read-only, and nothing sends it to the model.
- The evaluation harness (#7) can read outcomes and labels from the log.
- Any later change that removes or renames a field, or changes its meaning, still needs a new ADR.
