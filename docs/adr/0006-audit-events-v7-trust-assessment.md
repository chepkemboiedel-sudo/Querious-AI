# ADR 0006: Audit event model version 7 (trust assessment)

- Status: Proposed for Issue #34. The owner's decisions are recorded on #34 (comments of 2026-12-11T19:28:59Z and 2026-12-12T03:20:12Z):
  - a new `trust_assessment` event with the level, reasons, signals and `trust-policy-v1`;
  - ADR 0006 / events v7, with numbers following merge order (#35 merged first, with ADR 0005 / v6);
  - built after #35, so incomplete provenance always means Not available;
  - any check outcome of `warning`, or a truncated result, gives Low (RC-17);
  - reasons use POLICY terms and state that verification support is not a probability that the answer is correct.

This ADR ships in the same PR as the code, as ADRs 0001–0005 did. The owner's GitHub approval of that PR accepts it.
- Date: 2026-12-12
- Rule or contract affected: the 🔒 audit event model (ARCHITECTURE.md §5, `backend/app/audit/events.py`). The 🔒 policy-versions contract gains its trust-policy string, `trust-policy-v1`, in `backend/app/pipeline/trust.py`, as ADR 0004 anticipated. No hard rule changes.

## Context

Issue #34 (TMP-24) adds the deterministic trust policy (RC-17, US-05, DD-08). One acceptance criterion says "the policy version and signals are stored in the audit record". H10 and H11 require the level to come from the fixed policy and recorded signals, never from a model, and the Verification support card (TMP-27, #6) and the replay read it from the log. No event in version 6 can hold a level, its reasons or its signals.

## Decision

Extend the model to `schema_version` 7 with one new event type, following the additive rule of ADR 0001:

- `trust_assessment`: written once for each attempt that reaches the release decision, which is after its result checks raised no correction signal and its provenance was built. Fields:
  - `level`: `high`, `medium`, `low` or `not_available`;
  - `reasons`: the templated sentences. The first names the level ("Verification support: …"), and the last is the note "Verification support is not a probability that the answer is correct.";
  - `blocked_by`: for Not available, the signals that blocked it (`interpretation`, `stages`, `failed_checks`, `unavailable_checks`, `provenance`);
  - `signals`: the inputs as recorded. These are the interpretation (`clear`, `chosen` or `unresolved`), the stages, the attempt number, each check with its outcome (`passed`, `failed`, `warning`, `unavailable` or `not_run`), whether it is mandatory, and its detail, truncation, and provenance completeness with what is missing;
  - `policy_version`: `trust-policy-v1`.

The event holds no percentage and no score. Check details are the checks' own text, which holds names and limits only (H4). The table, the append-only triggers and the read rules stay the same. Rows from versions 1 to 6 read back unchanged.

The pipeline now blocks through the policy. When the level is Not available, the run ends with honest failure:
- an unavailable or missing mandatory check gives `checks_unavailable`;
- incomplete provenance gives `provenance_incomplete`;
- there is no retry and no number (H5, H6).

A failed check is still a correction signal (H6). An attempt that ends that way has no `trust_assessment`, because it never reached the release decision.

## Consequences

- The Verification support card and the replay read each answer's level and reasons from the log; nothing is reconstructed (H10, AR-7, H11).
- Changing a policy rule or a reason template bumps `TRUST_POLICY_VERSION`. Older events keep the version they were written with.
- Any later change that removes or renames a field, or changes its meaning, still needs a new ADR.
